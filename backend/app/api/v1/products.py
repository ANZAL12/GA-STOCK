from typing import Annotated, Optional
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

import json
from app.api.deps import get_current_user, require_admin
from app.core.websocket_manager import ws_manager
from app.database import get_db
from app.models.audit import AuditLog
from app.models.category import Category
from app.models.enums import SerialStatus, UserRole
from app.models.inward import InwardBatch, InwardLine
from app.models.outward import OutwardBatch, OutwardLine
from app.models.product import Product
from app.models.return_ import Return
from app.models.serial import SerialNumber
from app.models.shop import Shop
from app.models.tally import TallyVoucherItem
from app.models.user import User
from app.schemas.product import (
    ProductCreate,
    BulkProductCreate,
    BulkProductCreateResponse,
    PaginatedProductResponse,
    ProductMergeRequest,
    ProductResponse,
    ProductUpdate,
    ProductSerialItem,
    ProductBrandAssignRequest,
)

router = APIRouter(prefix="/products", tags=["products"])


async def _get_dispatched_counts_map(
    db: AsyncSession, product_ids: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Return raw active OutwardLine counts (matched + recorded-only) per product."""
    if not product_ids:
        return {}
    stmt = (
        select(OutwardLine.product_id, func.count(OutwardLine.id))
        .join(OutwardBatch, OutwardLine.batch_id == OutwardBatch.id)
        .where(
            OutwardLine.product_id.in_(product_ids),
            OutwardLine.is_cancelled == False,
            OutwardBatch.is_cancelled == False,
        )
        .group_by(OutwardLine.product_id)
    )
    result = await db.execute(stmt)
    return {pid: int(cnt or 0) for pid, cnt in result.all()}


def _build_product_response(
    product: Product,
    category_name: Optional[str],
    has_dual_serial: bool,
    raw_dispatched_count: int,
) -> ProductResponse:
    """Build a ProductResponse with normalized stock and dispatched unit counts."""
    resp = ProductResponse.model_validate(product)
    resp.current_stock_qty = max(0, product.current_stock_qty)
    resp.category_name = category_name
    resp.has_dual_serial = has_dual_serial
    resp.dispatched_qty = (
        raw_dispatched_count // 2 if has_dual_serial else raw_dispatched_count
    )
    return resp


def _apply_product_filters(
    query,
    *,
    is_active: Optional[bool],
    category_id: Optional[uuid.UUID],
    q: Optional[str],
    source: Optional[str] = None,
):
    """Apply active status, category, source, and multi-token search filters to a Product+Category query."""
    if is_active is not None:
        query = query.where(Product.is_active == is_active)

    if category_id:
        query = query.where(Product.category_id == category_id)

    if source and source.strip():
        query = query.where(func.upper(Product.source) == source.strip().upper())

    if q and q.strip():
        tokens = [t.strip().lower() for t in q.strip().split() if t.strip()]
        for token in tokens:
            t_term = f"%{token}%"
            conditions = [
                Product.name.ilike(t_term),
                Product.brand.ilike(t_term),
                Product.model.ilike(t_term),
                Product.sku.ilike(t_term),
                Product.tally_part_number.ilike(t_term),
                Product.description.ilike(t_term),
                Category.name.ilike(t_term),
            ]
            norm_token = re.sub(r"[^a-z0-9]", "", token)
            if norm_token and norm_token != token:
                norm_term = f"%{norm_token}%"
                conditions.append(func.regexp_replace(Product.model, "[^a-zA-Z0-9]", "", "g").ilike(norm_term))
                conditions.append(func.regexp_replace(Product.name, "[^a-zA-Z0-9]", "", "g").ilike(norm_term))
            query = query.where(or_(*conditions))
    return query


_PRODUCT_LIST_ORDER = (
    (Product.current_stock_qty > 0).desc(),
    Product.current_stock_qty.desc(),
    Product.name.asc(),
)


@router.get("", response_model=list[ProductResponse])
async def list_products(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    q: Optional[str] = Query(None, description="Search query across name, brand, model, SKU"),
    category_id: Optional[uuid.UUID] = Query(None, description="Filter by category"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    active_only: Optional[bool] = Query(None, description="Compatibility alias for is_active"),
) -> list[ProductResponse]:
    """
    Search and list products with real-time stock counts.
    Accessible by both admin and staff.
    Admins can see both active and deactivated products unless filtered.
    Staff members see active products by default.
    """
    if active_only is not None and is_active is None:
        is_active = active_only

    if current_user.role != UserRole.admin and is_active is None:
        is_active = True

    query = _apply_product_filters(
        select(
            Product,
            Category.name.label("category_name"),
            Category.has_dual_serial.label("has_dual_serial"),
        )
        .join(Category, Product.category_id == Category.id)
        .order_by(*_PRODUCT_LIST_ORDER),
        is_active=is_active,
        category_id=category_id,
        q=q,
    )

    result = await db.execute(query)
    rows = result.all()

    dispatched_map = await _get_dispatched_counts_map(db, [prod.id for prod, _, _ in rows])
    return [
        _build_product_response(prod, cat_name, bool(has_dual), dispatched_map.get(prod.id, 0))
        for prod, cat_name, has_dual in rows
    ]


@router.get("/paginated", response_model=PaginatedProductResponse)
async def list_products_paginated(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    q: Optional[str] = Query(None, description="Search query across name, brand, model, SKU"),
    category_id: Optional[uuid.UUID] = Query(None, description="Filter by category"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    source: Optional[str] = Query(None, description="Filter by source: e.g. TALLY or MANUAL"),
    sort: Optional[str] = Query(None, description="Optional sort: 'newest'"),
    limit: int = Query(48, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> PaginatedProductResponse:
    """Paginated product catalog endpoint for fast Stock page loading across thousands of models."""
    if current_user.role != UserRole.admin and is_active is None:
        is_active = True

    counts_res = await db.execute(
        select(Product.is_active, func.count(Product.id)).group_by(Product.is_active)
    )
    active_count = 0
    deactivated_count = 0
    for flag, cnt in counts_res.all():
        if flag:
            active_count = int(cnt or 0)
        else:
            deactivated_count = int(cnt or 0)

    count_query = _apply_product_filters(
        select(func.count(Product.id)).join(Category, Product.category_id == Category.id),
        is_active=is_active,
        category_id=category_id,
        q=q,
        source=source,
    )
    total = int((await db.execute(count_query)).scalar_one() or 0)

    order_clauses = (
        (Product.created_at.desc(), Product.name.asc())
        if sort and sort.strip().lower() == "newest"
        else _PRODUCT_LIST_ORDER
    )

    data_query = _apply_product_filters(
        select(
            Product,
            Category.name.label("category_name"),
            Category.has_dual_serial.label("has_dual_serial"),
        )
        .join(Category, Product.category_id == Category.id)
        .order_by(*order_clauses),
        is_active=is_active,
        category_id=category_id,
        q=q,
        source=source,
    ).limit(limit).offset(offset)

    rows = (await db.execute(data_query)).all()
    dispatched_map = await _get_dispatched_counts_map(db, [prod.id for prod, _, _ in rows])
    items = [
        _build_product_response(prod, cat_name, bool(has_dual), dispatched_map.get(prod.id, 0))
        for prod, cat_name, has_dual in rows
    ]

    return PaginatedProductResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        active_count=active_count,
        deactivated_count=deactivated_count,
    )


@router.get("/brands", response_model=list[str])
async def list_brands(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[str]:
    """
    Get distinct brand names from previously added products.
    """
    result = await db.execute(
        select(func.trim(Product.brand))
        .where(Product.brand.isnot(None), func.trim(Product.brand) != "")
        .distinct()
        .order_by(func.trim(Product.brand).asc())
    )
    raw_brands = [b for b, in result.all() if b]
    seen = set()
    unique_brands = []
    for b in raw_brands:
        clean = b.strip()
        key = clean.upper()
        if key not in seen:
            seen.add(key)
            unique_brands.append(clean)
    return sorted(unique_brands, key=lambda s: s.upper())


@router.get("/{product_id}", response_model=ProductResponse)
async def get_product(
    product_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductResponse:
    """
    Get a single product by ID.
    """
    query = (
        select(
            Product,
            Category.name.label("category_name"),
            Category.has_dual_serial.label("has_dual_serial"),
        )
        .join(Category, Product.category_id == Category.id)
        .where(Product.id == product_id)
    )
    result = await db.execute(query)
    row = result.first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    prod, cat_name, has_dual = row
    dispatched_map = await _get_dispatched_counts_map(db, [prod.id])
    return _build_product_response(
        prod, cat_name, bool(has_dual), dispatched_map.get(prod.id, 0)
    )


async def _resolve_category_for_dual_serial(
    db: AsyncSession,
    cat: Category,
    desired_dual: bool,
) -> tuple[Category, Optional[Category]]:
    """
    Resolve an existing or newly created counterpart Category when a product's
    desired has_dual_serial differs from the selected category.
    """
    if desired_dual == cat.has_dual_serial:
        return cat, None

    base_name = cat.name.strip()
    stripped_root = re.sub(r"\s+\((?:Dual|Single)(?:\s+[a-f0-9]{4})?\)$", "", base_name, flags=re.IGNORECASE).strip()

    if base_name.lower() in ("general", "general appliances"):
        candidates = ["General"] if desired_dual else ["General Appliances"]
    elif desired_dual:
        candidates = [
            *([stripped_root] if stripped_root and stripped_root.lower() != base_name.lower() else []),
            f"{(stripped_root or base_name)[:90]} (Dual)",
            f"{(stripped_root or base_name)[:95]} AC",
        ]
    else:
        candidates = [
            *([stripped_root] if stripped_root and stripped_root.lower() != base_name.lower() else []),
            f"{(stripped_root or base_name)[:88]} (Single)",
            f"{(stripped_root or base_name)[:85]} Appliances",
        ]

    # Deduplicate candidate names while preserving priority order
    seen_cand: set[str] = set()
    unique_candidates: list[str] = []
    for c in candidates:
        low = c.lower()
        if low not in seen_cand:
            seen_cand.add(low)
            unique_candidates.append(c)

    existing_res = await db.execute(
        select(Category).where(func.lower(Category.name).in_(list(seen_cand)))
    )
    existing_by_lower = {c.name.lower(): c for c in existing_res.scalars().all()}
    alt_cat = next(
        (
            existing_by_lower[c.lower()]
            for c in unique_candidates
            if c.lower() in existing_by_lower and existing_by_lower[c.lower()].has_dual_serial == desired_dual
        ),
        None,
    )
    if alt_cat:
        if not alt_cat.is_active:
            alt_cat.is_active = True
        return alt_cat, None

    chosen_name = next((c for c in unique_candidates if c.lower() not in existing_by_lower), None)
    if not chosen_name:
        suffix = "Dual" if desired_dual else "Single"
        chosen_name = f"{(stripped_root or base_name)[:80]} ({suffix} {str(uuid.uuid4())[:4]})"

    created_alt_cat = Category(
        name=chosen_name[:100],
        has_dual_serial=desired_dual,
        is_active=True,
        source="SYSTEM",
    )
    db.add(created_alt_cat)
    await db.flush()
    return created_alt_cat, created_alt_cat


async def _broadcast_created_category(cat: Optional[Category]) -> None:
    """Broadcast a newly created counterpart category over WebSocket."""
    if not cat:
        return
    await ws_manager.broadcast("category_created", {
        "id": str(cat.id),
        "name": cat.name,
        "has_dual_serial": cat.has_dual_serial,
        "is_active": cat.is_active,
        "source": cat.source,
        "product_count": 1,
    })


@router.post("", response_model=ProductResponse, status_code=status.HTTP_201_CREATED)
async def create_product(
    req: ProductCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductResponse:
    """
    Add a new product model (accessible by staff and admin).
    Mobile may omit brand and category_id (auto-resolved to PENDING/default category)
    so Admin maps the official Tally brand/category during verification.
    """
    clean_model = req.model.strip()
    clean_brand = req.brand.strip() if req.brand and req.brand.strip() else "PENDING"
    clean_name = (
        req.name.strip()
        if req.name and req.name.strip()
        else (clean_model if clean_brand == "PENDING" else f"{clean_brand} {clean_model}".strip())
    )

    created_alt_cat: Optional[Category] = None
    if req.category_id is not None:
        cat_res = await db.execute(select(Category).where(Category.id == req.category_id))
        cat = cat_res.scalar_one_or_none()
        if not cat:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Selected category does not exist")
        target_cat = cat
        if req.has_dual_serial is not None:
            target_cat, created_alt_cat = await _resolve_category_for_dual_serial(db, cat, req.has_dual_serial)
    else:
        desired_dual = bool(req.has_dual_serial)
        preferred_names = ["General", "AC"] if desired_dual else ["General Appliances", "General (Single)"]
        cat_res = await db.execute(
            select(Category).where(
                func.lower(Category.name).in_([n.lower() for n in preferred_names]),
                Category.has_dual_serial == desired_dual,
                Category.is_active == True,
            )
        )
        target_cat = cat_res.scalars().first()
        if not target_cat:
            fallback_res = await db.execute(
                select(Category).where(
                    Category.has_dual_serial == desired_dual,
                    Category.is_active == True,
                ).limit(1)
            )
            target_cat = fallback_res.scalar_one_or_none()
        if not target_cat:
            def_name = "General" if desired_dual else "General Appliances"
            target_cat = Category(
                name=def_name,
                has_dual_serial=desired_dual,
                is_active=True,
                source="MANUAL",
            )
            db.add(target_cat)
            await db.flush()
            created_alt_cat = target_cat

    # Verify SKU uniqueness if provided
    clean_sku = req.sku.strip() if req.sku else None
    if clean_sku:
        existing_sku = await db.execute(select(Product).where(Product.sku == clean_sku))
        if existing_sku.scalar_one_or_none():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"SKU '{clean_sku}' is already in use")

    opening_qty = max(0, req.opening_stock_qty)

    product = Product(
        name=clean_name,
        sku=clean_sku,
        category_id=target_cat.id,
        brand=clean_brand,
        model=clean_model,
        size_capacity=req.size_capacity.strip() if req.size_capacity else None,
        unit=req.unit.strip() if req.unit else "piece",
        serial_number_required=req.serial_number_required,
        description=req.description.strip() if req.description else None,
        opening_stock_qty=opening_qty,
        current_stock_qty=opening_qty,
        has_had_inward=False,
        is_active=True,
        source="MANUAL",
    )
    db.add(product)
    await db.flush()

    audit = AuditLog(
        user_id=current_user.id,
        action="PRODUCT_CREATED",
        entity_type="product",
        entity_id=str(product.id),
        details={
            "name": product.name,
            "brand": product.brand,
            "model": product.model,
            "opening_stock_qty": product.opening_stock_qty,
            "has_dual_serial": target_cat.has_dual_serial,
        },
    )
    db.add(audit)

    await db.commit()
    await db.refresh(product)

    await _broadcast_created_category(created_alt_cat)

    resp = ProductResponse.model_validate(product)
    resp.category_name = target_cat.name
    resp.has_dual_serial = target_cat.has_dual_serial

    await ws_manager.broadcast("product_created", json.loads(resp.model_dump_json()))
    return resp


@router.post("/bulk", response_model=BulkProductCreateResponse, status_code=status.HTTP_201_CREATED)
async def bulk_create_products(
    req: BulkProductCreate,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> BulkProductCreateResponse:
    """
    Admin only: bulk add product models under a category and brand.
    Opening stock default to 0 (or specified opening_stock_qty).
    Skips models that already exist for this brand.
    """
    cat_res = await db.execute(select(Category).where(Category.id == req.category_id))
    cat = cat_res.scalar_one_or_none()
    if not cat:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Selected category does not exist")

    clean_brand = req.brand.strip()
    if not clean_brand:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Brand name is required")

    # Clean and de-duplicate incoming models list while preserving order
    seen_raw = set()
    cleaned_models = []
    for m in req.models:
        s = m.strip()
        if s and s.lower() not in seen_raw:
            seen_raw.add(s.lower())
            cleaned_models.append(s)

    if not cleaned_models:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="At least one valid model number is required")

    # Check which models already exist in DB for this brand
    existing_res = await db.execute(
        select(Product.model).where(
            func.lower(Product.brand) == clean_brand.lower(),
            func.lower(Product.model).in_([m.lower() for m in cleaned_models]),
        )
    )
    existing_in_db = {row[0].lower() for row in existing_res.fetchall()}

    opening_qty = max(0, req.opening_stock_qty)
    new_products = []
    skipped_models = []

    for model_str in cleaned_models:
        if model_str.lower() in existing_in_db:
            skipped_models.append(model_str)
            continue

        prod_name = f"{clean_brand} {model_str}".strip()
        product = Product(
            name=prod_name,
            sku=None,
            category_id=req.category_id,
            brand=clean_brand,
            model=model_str,
            size_capacity=None,
            unit="piece",
            serial_number_required=True,
            description=req.description.strip() if req.description else None,
            opening_stock_qty=opening_qty,
            current_stock_qty=opening_qty,
            has_had_inward=False,
            is_active=True,
            source="MANUAL",
        )
        db.add(product)
        new_products.append(product)

    if new_products:
        await db.flush()

        audit = AuditLog(
            user_id=admin.id,
            action="BULK_PRODUCTS_CREATED",
            entity_type="product",
            entity_id=str(new_products[0].id),
            details={
                "brand": clean_brand,
                "category_id": str(req.category_id),
                "category_name": cat.name,
                "created_count": len(new_products),
                "skipped_count": len(skipped_models),
                "models": [p.model for p in new_products],
            },
        )
        db.add(audit)
        await db.commit()

        for p in new_products:
            await db.refresh(p)

    created_responses = []
    for prod in new_products:
        resp = ProductResponse.model_validate(prod)
        resp.category_name = cat.name
        resp.has_dual_serial = cat.has_dual_serial
        created_responses.append(resp)
        await ws_manager.broadcast("product_created", json.loads(resp.model_dump_json()))

    return BulkProductCreateResponse(
        created_count=len(created_responses),
        skipped_count=len(skipped_models),
        created=created_responses,
        skipped_models=skipped_models,
    )



@router.put("/{product_id}", response_model=ProductResponse)
async def update_product(
    product_id: uuid.UUID,
    req: ProductUpdate,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductResponse:
    """
    Admin only: edit product details.
    """
    result = await db.execute(select(Product).where(Product.id == product_id))
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    created_alt_cat: Optional[Category] = None
    target_cat_id = req.category_id if req.category_id is not None else product.category_id
    cat_res = await db.execute(select(Category).where(Category.id == target_cat_id))
    cat = cat_res.scalar_one_or_none()
    if req.category_id is not None and not cat:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Selected category does not exist")

    if cat and req.has_dual_serial is not None and req.has_dual_serial != cat.has_dual_serial:
        target_cat, created_alt_cat = await _resolve_category_for_dual_serial(db, cat, req.has_dual_serial)
        product.category_id = target_cat.id
    elif req.category_id is not None:
        product.category_id = req.category_id

    if req.sku is not None:
        clean_sku = req.sku.strip() if req.sku else None
        if clean_sku:
            existing_sku = await db.execute(
                select(Product).where(Product.sku == clean_sku, Product.id != product_id)
            )
            if existing_sku.scalar_one_or_none():
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"SKU '{clean_sku}' is already in use")
        product.sku = clean_sku

    if req.name is not None:
        product.name = req.name.strip()
    if req.brand is not None:
        product.brand = req.brand.strip()
    if req.model is not None:
        product.model = req.model.strip()
    if req.size_capacity is not None:
        product.size_capacity = req.size_capacity.strip() if req.size_capacity else None
    if req.unit is not None:
        product.unit = req.unit.strip()
    if req.serial_number_required is not None:
        product.serial_number_required = req.serial_number_required
    if req.description is not None:
        product.description = req.description.strip() if req.description else None
    if req.is_active is not None:
        product.is_active = req.is_active

    # Opening stock adjustment: permitted by admin even after inward transactions have started
    if req.opening_stock_qty is not None and req.opening_stock_qty != product.opening_stock_qty:
        # Adjust current_stock_qty by the difference
        diff = req.opening_stock_qty - product.opening_stock_qty
        new_current = product.current_stock_qty + diff
        if new_current < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"New opening stock of {req.opening_stock_qty} would cause negative current stock ({new_current}).",
            )
        old_opening = product.opening_stock_qty
        old_current = product.current_stock_qty
        product.opening_stock_qty = req.opening_stock_qty
        product.current_stock_qty = new_current

        audit_stock = AuditLog(
            user_id=admin.id,
            action="PRODUCT_OPENING_STOCK_EDITED",
            entity_type="product",
            entity_id=str(product.id),
            details={
                "name": product.name,
                "old_opening_stock": old_opening,
                "new_opening_stock": req.opening_stock_qty,
                "old_current_stock": old_current,
                "new_current_stock": new_current,
                "diff": diff,
                "has_had_inward": product.has_had_inward,
            },
        )
        db.add(audit_stock)

    audit = AuditLog(
        user_id=admin.id,
        action="PRODUCT_UPDATED",
        entity_type="product",
        entity_id=str(product.id),
        details={"name": product.name, "is_active": product.is_active},
    )
    db.add(audit)

    await db.commit()
    await db.refresh(product)

    # Fetch category
    cat_res = await db.execute(select(Category).where(Category.id == product.category_id))
    cat = cat_res.scalar_one_or_none()

    dispatched_map = await _get_dispatched_counts_map(db, [product.id])
    resp = _build_product_response(
        product,
        cat.name if cat else None,
        bool(cat.has_dual_serial) if cat else False,
        dispatched_map.get(product.id, 0),
    )

    await _broadcast_created_category(created_alt_cat)
    await ws_manager.broadcast("product_updated", json.loads(resp.model_dump_json()))
    return resp


@router.post("/{product_id}/merge", response_model=ProductResponse)
async def merge_products(
    product_id: uuid.UUID,
    req: ProductMergeRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductResponse:
    """
    Admin only: combine all data (serials, inward/outward history, returns, Tally bill links, stock)
    from source `product_id` into `req.target_product_id`, then delete the source duplicate product.
    """
    if product_id == req.target_product_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot combine a model with itself.",
        )

    ordered_ids = sorted([product_id, req.target_product_id], key=str)
    locked_res = await db.execute(
        select(Product).where(Product.id.in_(ordered_ids)).with_for_update()
    )
    locked_by_id = {p.id: p for p in locked_res.scalars().all()}
    source = locked_by_id.get(product_id)
    target = locked_by_id.get(req.target_product_id)

    if not source:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source product not found.")
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target product not found.")

    # Move all child foreign-key references from source -> target
    moved_counts: dict[str, int] = {}
    for table_key, model_cls in (
        ("serial_numbers", SerialNumber),
        ("inward_batches", InwardBatch),
        ("outward_batches", OutwardBatch),
        ("outward_lines", OutwardLine),
        ("returns", Return),
        ("tally_voucher_items", TallyVoucherItem),
    ):
        res = await db.execute(
            update(model_cls)
            .where(model_cls.product_id == source.id)
            .values(product_id=target.id)
        )
        moved_counts[table_key] = int(res.rowcount or 0)

    # Combine stock quantities and preserve missing metadata on target
    source_name = source.name
    source_brand = source.brand
    source_model = source.model
    source_sku = source.sku
    source_tally_guid = source.tally_guid
    source_tally_part_number = source.tally_part_number
    target.opening_stock_qty = max(0, int(target.opening_stock_qty or 0) + int(source.opening_stock_qty or 0))
    target.current_stock_qty = max(0, int(target.current_stock_qty or 0) + int(source.current_stock_qty or 0))
    target.has_had_inward = bool(target.has_had_inward or source.has_had_inward)
    if not target.tally_guid and source.tally_guid:
        target.tally_guid = source.tally_guid
    if not target.tally_part_number and source.tally_part_number:
        target.tally_part_number = source.tally_part_number
    if not target.description and source.description:
        target.description = source.description

    # Clear source SKU and delete source before inheriting SKU on target
    source.sku = None
    await db.delete(source)
    await db.flush()

    if not target.sku and source_sku:
        target.sku = source_sku

    audit = AuditLog(
        user_id=admin.id,
        action="PRODUCT_MERGED",
        entity_type="product",
        entity_id=str(target.id),
        details={
            "source_product_id": str(product_id),
            "source_name": source_name,
            "source_brand": source_brand,
            "source_model": source_model,
            "source_tally_guid": source_tally_guid,
            "source_tally_part_number": source_tally_part_number,
            "target_product_id": str(target.id),
            "target_name": target.name,
            "target_model": target.model,
            "moved_counts": moved_counts,
        },
    )
    db.add(audit)

    await db.commit()
    await db.refresh(target)

    cat_res = await db.execute(select(Category).where(Category.id == target.category_id))
    cat = cat_res.scalar_one_or_none()
    dispatched_map = await _get_dispatched_counts_map(db, [target.id])
    resp = _build_product_response(
        target,
        cat.name if cat else None,
        bool(cat.has_dual_serial) if cat else False,
        dispatched_map.get(target.id, 0),
    )

    await ws_manager.broadcast("product_deleted", {"id": str(product_id)})
    await ws_manager.broadcast("product_updated", json.loads(resp.model_dump_json()))
    await ws_manager.broadcast(
        "stock_updated",
        {"product_id": str(target.id), "current_stock_qty": target.current_stock_qty},
    )
    return resp


@router.delete("/{product_id}", response_model=ProductResponse)
async def deactivate_product(
    product_id: uuid.UUID,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductResponse:
    """
    Admin only: deactivate product.
    Products are NEVER hard-deleted to preserve transaction history and serial audit integrity.
    """
    result = await db.execute(select(Product).where(Product.id == product_id))
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    product.is_active = False

    audit = AuditLog(
        user_id=admin.id,
        action="PRODUCT_DEACTIVATED",
        entity_type="product",
        entity_id=str(product.id),
        details={"name": product.name},
    )
    db.add(audit)

    await db.commit()
    await db.refresh(product)

    cat_res = await db.execute(select(Category).where(Category.id == product.category_id))
    cat = cat_res.scalar_one_or_none()
    dispatched_map = await _get_dispatched_counts_map(db, [product.id])
    resp = _build_product_response(
        product,
        cat.name if cat else None,
        bool(cat.has_dual_serial) if cat else False,
        dispatched_map.get(product.id, 0),
    )

    await ws_manager.broadcast("product_deleted", {"id": str(product_id)})
    await ws_manager.broadcast("product_updated", json.loads(resp.model_dump_json()))
    return resp


@router.post("/{product_id}/reactivate", response_model=ProductResponse)
async def reactivate_product(
    product_id: uuid.UUID,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductResponse:
    """
    Admin only: reactivate a previously deactivated product model.
    """
    result = await db.execute(select(Product).where(Product.id == product_id))
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    product.is_active = True

    audit = AuditLog(
        user_id=admin.id,
        action="PRODUCT_REACTIVATED",
        entity_type="product",
        entity_id=str(product.id),
        details={"name": product.name},
    )
    db.add(audit)

    await db.commit()
    await db.refresh(product)

    cat_res = await db.execute(select(Category).where(Category.id == product.category_id))
    cat = cat_res.scalar_one_or_none()

    dispatched_map = await _get_dispatched_counts_map(db, [product.id])
    resp = _build_product_response(
        product,
        cat.name if cat else None,
        bool(cat.has_dual_serial) if cat else False,
        dispatched_map.get(product.id, 0),
    )

    await ws_manager.broadcast("product_updated", json.loads(resp.model_dump_json()))
    return resp


ALLOWED_BRANDS = ["GENERAL", "HAIER", "FORMENTY", "CARRIER", "ROCKWELL", "MIDEA"]


@router.post("/{product_id}/assign-brand", response_model=ProductResponse)
async def assign_product_brand(
    product_id: uuid.UUID,
    req: ProductBrandAssignRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductResponse:
    """
    Staff / Admin: assign a confirmed brand to a product model.
    Supported brands: GENERAL, HAIER, FORMENTY, CARRIER, ROCKWELL, MIDEA.
    Automatically links or switches to the correct category and dual-serial status.
    """
    norm_brand = req.brand.strip().upper()
    if norm_brand not in ALLOWED_BRANDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid brand '{req.brand}'. Must be one of: {', '.join(ALLOWED_BRANDS)}",
        )

    result = await db.execute(select(Product).where(Product.id == product_id))
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    created_alt_cat: Optional[Category] = None
    target_cat: Optional[Category] = None
    if req.category_id:
        c_res = await db.execute(select(Category).where(Category.id == req.category_id))
        target_cat = c_res.scalar_one_or_none()

    desired_dual = req.has_dual_serial

    if not target_cat:
        all_cats_res = await db.execute(select(Category).where(Category.is_active == True))
        all_cats = all_cats_res.scalars().all()

        # Filter categories matching desired dual-serial status if specified
        if desired_dual is not None:
            matching_cats = [c for c in all_cats if c.has_dual_serial == desired_dual]
        else:
            matching_cats = all_cats

        if norm_brand == "GENERAL":
            target_cat = next(
                (c for c in matching_cats if "general" in c.name.lower()),
                None,
            )
        elif norm_brand == "CARRIER":
            target_cat = next((c for c in matching_cats if "carrier" in c.name.lower()), None)
            if not target_cat and desired_dual is True:
                target_cat = next((c for c in matching_cats if c.name.strip().upper() == "AC"), None)
        elif norm_brand == "HAIER":
            target_cat = next((c for c in matching_cats if "haier" in c.name.lower()), None)
            if not target_cat and desired_dual is True:
                target_cat = next((c for c in matching_cats if c.name.strip().upper() == "AC"), None)
        elif norm_brand == "MIDEA":
            target_cat = next((c for c in matching_cats if "midea" in c.name.lower()), None)
            if not target_cat and desired_dual is True:
                target_cat = next((c for c in matching_cats if c.name.strip().upper() == "AC"), None)
        elif norm_brand == "ROCKWELL":
            target_cat = next(
                (c for c in matching_cats if "rockwell" in c.name.lower()),
                next((c for c in matching_cats if "celfrost" in c.name.lower()), None),
            )
        elif norm_brand == "FORMENTY":
            if desired_dual is True:
                target_cat = next((c for c in matching_cats if "ac" in c.name.lower() and "formenty" in c.name.lower()), None)
            elif desired_dual is False:
                target_cat = next((c for c in matching_cats if "led" in c.name.lower() and "formenty" in c.name.lower()), None)
            if not target_cat:
                target_cat = next((c for c in matching_cats if "formenty" in c.name.lower()), None)

    # If category not found matching brand and dual/single status, create one
    if not target_cat:
        is_dual = desired_dual if desired_dual is not None else (norm_brand in ("GENERAL", "CARRIER", "HAIER", "MIDEA"))
        cat_suffix = "AC" if is_dual else "Appliances"
        cat_title = f"{norm_brand.title()} {cat_suffix}" if norm_brand != "GENERAL" else ("General" if is_dual else "General Appliances")
        target_cat = Category(
            name=cat_title,
            has_dual_serial=is_dual,
            is_active=True,
            source="SYSTEM",
        )
        db.add(target_cat)
        await db.flush()
        created_alt_cat = target_cat

    old_brand = product.brand
    product.brand = norm_brand
    product.category_id = target_cat.id

    # Also update any other auto-created product with identical model name
    if product.model:
        matching_prods_res = await db.execute(
            select(Product).where(
                Product.id != product.id,
                func.lower(Product.model) == product.model.strip().lower(),
            )
        )
        for other_p in matching_prods_res.scalars().all():
            other_p.brand = norm_brand
            other_p.category_id = target_cat.id

    audit = AuditLog(
        user_id=current_user.id,
        action="PRODUCT_BRAND_ASSIGNED",
        entity_type="product",
        entity_id=str(product.id),
        details={
            "old_brand": old_brand,
            "new_brand": norm_brand,
            "category_id": str(target_cat.id),
            "category_name": target_cat.name,
            "has_dual_serial": target_cat.has_dual_serial,
        },
    )
    db.add(audit)

    await db.commit()
    await db.refresh(product)

    dispatched_map = await _get_dispatched_counts_map(db, [product.id])
    resp = _build_product_response(
        product,
        target_cat.name,
        bool(target_cat.has_dual_serial),
        dispatched_map.get(product.id, 0),
    )

    await _broadcast_created_category(created_alt_cat)
    await ws_manager.broadcast("product_updated", json.loads(resp.model_dump_json()))
    return resp


@router.get("/{product_id}/serials", response_model=list[ProductSerialItem])
async def list_product_serials(
    product_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[ProductSerialItem]:
    """
    Get all scanned serial numbers for a specific product.
    Includes both in-stock available serials and dispatched serials with full details.
    """
    prod_res = await db.execute(select(Product).where(Product.id == product_id))
    product = prod_res.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    # 1. Active outward subquery per serial
    outward_subq = (
        select(
            OutwardLine.serial_number_id,
            OutwardLine.transaction_date.label("outward_date"),
            OutwardBatch.delivery_reference.label("outward_ref"),
            Shop.name.label("shop_name"),
            Shop.city.label("shop_city"),
        )
        .join(OutwardBatch, OutwardLine.batch_id == OutwardBatch.id)
        .join(Shop, OutwardLine.shop_id == Shop.id)
        .where(
            OutwardLine.is_cancelled == False,
            OutwardBatch.is_cancelled == False,
        )
        .distinct(OutwardLine.serial_number_id)
        .order_by(OutwardLine.serial_number_id, OutwardLine.created_at.desc())
        .subquery()
    )

    # 2. Tracked serials
    query = (
        select(
            SerialNumber.id,
            SerialNumber.serial_number,
            SerialNumber.status,
            SerialNumber.unit_type,
            SerialNumber.created_at,
            InwardBatch.transaction_date.label("inward_date"),
            InwardBatch.invoice_reference.label("inward_ref"),
            InwardBatch.inward_type.label("inward_type"),
            outward_subq.c.shop_name,
            outward_subq.c.shop_city,
            outward_subq.c.outward_date,
            outward_subq.c.outward_ref,
        )
        .outerjoin(InwardLine, InwardLine.serial_number_id == SerialNumber.id)
        .outerjoin(InwardBatch, InwardLine.batch_id == InwardBatch.id)
        .outerjoin(outward_subq, outward_subq.c.serial_number_id == SerialNumber.id)
        .where(SerialNumber.product_id == product_id)
        .order_by(SerialNumber.created_at.desc())
    )
    rows = (await db.execute(query)).all()

    items: list[ProductSerialItem] = []
    seen_ids = set()

    for r in rows:
        if r.id in seen_ids:
            continue
        seen_ids.add(r.id)

        status_label = {
            SerialStatus.available: "Available",
            SerialStatus.dispatched: "Dispatched",
            SerialStatus.damaged: "Damaged",
            SerialStatus.lost: "Lost",
            SerialStatus.under_repair: "Under Repair",
            SerialStatus.returned: "Returned",
        }.get(r.status, r.status.value.capitalize())

        items.append(
            ProductSerialItem(
                id=str(r.id),
                serial_number=r.serial_number,
                status=r.status.value,
                status_label=status_label,
                unit_type=r.unit_type,
                inward_date=r.inward_date,
                inward_ref=r.inward_ref,
                inward_type=r.inward_type,
                shop_name=r.shop_name,
                shop_city=r.shop_city,
                outward_date=r.outward_date,
                delivery_ref=r.outward_ref,
                scanned_at=r.created_at,
                is_tracked=True,
            )
        )

    # 3. Unmatched or cross-product (model-mismatch) outward lines dispatched under this product
    unmatched_query = (
        select(
            OutwardLine.id,
            OutwardLine.serial_text,
            OutwardLine.serial_number_id,
            OutwardLine.unit_type,
            OutwardLine.transaction_date,
            OutwardLine.created_at,
            OutwardBatch.delivery_reference,
            Shop.name.label("shop_name"),
            Shop.city.label("shop_city"),
        )
        .join(OutwardBatch, OutwardLine.batch_id == OutwardBatch.id)
        .join(Shop, OutwardLine.shop_id == Shop.id)
        .outerjoin(SerialNumber, OutwardLine.serial_number_id == SerialNumber.id)
        .where(
            OutwardLine.product_id == product_id,
            OutwardLine.is_cancelled == False,
            OutwardBatch.is_cancelled == False,
            or_(
                OutwardLine.serial_number_id == None,
                SerialNumber.product_id != product_id,
            ),
        )
        .order_by(OutwardLine.created_at.desc())
    )
    unmatched_rows = (await db.execute(unmatched_query)).all()

    for u in unmatched_rows:
        items.append(
            ProductSerialItem(
                id=f"outward_{u.id}",
                serial_number=u.serial_text,
                status="dispatched",
                status_label="Model mismatch" if u.serial_number_id else "Recorded only",
                unit_type=u.unit_type,
                inward_date=None,
                inward_ref=None,
                inward_type=None,
                shop_name=u.shop_name,
                shop_city=u.shop_city,
                outward_date=u.transaction_date,
                delivery_ref=u.delivery_reference,
                scanned_at=u.created_at,
                is_tracked=False,
            )
        )

    return items