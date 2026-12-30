from datetime import date, datetime, timezone
from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_device_optional, get_current_user, require_admin
from app.core.timestamps import resolve_offline_timestamps
from app.core.websocket_manager import ws_manager
from app.database import get_db
from app.models.audit import AuditLog
from app.models.enums import HistoryAction, SerialStatus
from app.models.category import Category
from app.models.history import SerialHistory
from app.models.outward import OutwardBatch, OutwardLine
from app.models.product import Product
from app.models.serial import SerialNumber
from app.models.shop import Shop
from app.models.tally import TallySalesVoucher
from app.models.user import User
from app.schemas.outward import (
    BillBatchSummary,
    BillDetailResponse,
    BillListItem,
    CancelBillRequest,
    CancelBillResponse,
    PaginatedBillsResponse,
    OutwardBatchCreate,
    OutwardBatchResponse,
    OutwardCheckRefRequest,
    OutwardCheckRefResponse,
    OutwardCheckSerialRequest,
    OutwardCheckSerialResponse,
    OutwardLineResponse,
    OutwardMultiBatchCreate,
    OutwardMultiBatchResponse,
    OutwardProductBatchItem,
    UpdateOutwardLineRequest,
    UpdateOutwardLineResponse,
    DeleteOutwardLineResponse,
    UpdateBillRequest,
    UpdateBillResponse,
    DeleteBillResponse,
)

router = APIRouter(prefix="/outward", tags=["outward"])


@router.post("/check-serial", response_model=OutwardCheckSerialResponse)
async def check_serial(
    req: OutwardCheckSerialRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> OutwardCheckSerialResponse:
    """
    Real-time check for mobile scanning:
    Evaluates a scanned serial under the four cases defined in spec §5.
    Returns case number, badge color, and confirmation requirement.
    """
    clean_serial = req.serial_number.strip()
    if not clean_serial:
        raise HTTPException(status_code=400, detail="Serial number cannot be blank.")

    # 1. Query serial_numbers (with index seek & limit 1)
    query = (
        select(
            SerialNumber,
            Product.name.label("product_name"),
            Product.model.label("product_model"),
            Shop.name.label("last_shop_name"),
        )
        .join(Product, SerialNumber.product_id == Product.id)
        .outerjoin(Shop, SerialNumber.last_shop_id == Shop.id)
        .where(
            or_(
                SerialNumber.serial_number == clean_serial,
                SerialNumber.serial_number == clean_serial.upper(),
            )
        )
        .limit(1)
    )
    result = await db.execute(query)
    row = result.first()

    sn = None
    is_already_dispatched = False
    disp_shop_name = None
    disp_date = None
    registered_model_display = None
    prev_disp = None

    if row:
        sn, prod_name, prod_model, last_shop_name = row
        registered_model_display = f"{prod_name} ({prod_model})"
        # If the serial exists in our tracked inventory:
        # Check if its CURRENT status is 'dispatched'.
        # If it was returned via Inward Return, its status is now 'available', so it is in stock and free to dispatch!
        if sn.status == SerialStatus.dispatched:
            is_already_dispatched = True
            disp_shop_name = last_shop_name
            # Only query OutwardLine when currently marked dispatched to get last dispatch details
            prev_disp_res = await db.execute(
                select(OutwardLine, Shop.name.label("shop_name"))
                .join(Shop, OutwardLine.shop_id == Shop.id)
                .where(
                    or_(
                        OutwardLine.serial_text == clean_serial,
                        OutwardLine.serial_text == clean_serial.upper(),
                    ),
                    OutwardLine.is_cancelled == False,
                )
                .order_by(OutwardLine.transaction_date.desc())
                .limit(1)
            )
            prev_disp = prev_disp_res.first()
            if prev_disp:
                disp_line, s_name = prev_disp
                disp_shop_name = s_name or disp_shop_name
                disp_date = disp_line.transaction_date
    else:
        # Untracked pre-go-live serial (never recorded in serial_numbers):
        # Query OutwardLine with limit(1) using composite index to check if dispatched earlier
        prev_disp_res = await db.execute(
            select(OutwardLine, Shop.name.label("shop_name"))
            .join(Shop, OutwardLine.shop_id == Shop.id)
            .where(
                or_(
                    OutwardLine.serial_text == clean_serial,
                    OutwardLine.serial_text == clean_serial.upper(),
                ),
                OutwardLine.is_cancelled == False,
            )
            .order_by(OutwardLine.transaction_date.desc())
            .limit(1)
        )
        prev_disp = prev_disp_res.first()
        if prev_disp:
            is_already_dispatched = True
            disp_line, s_name = prev_disp
            disp_shop_name = s_name
            disp_date = disp_line.transaction_date

    # --- STRICT RULE: ONCE DISPATCHED, NEVER SCANNED OR DISPATCHED AGAIN ---
    if is_already_dispatched:
        shop_info = f" to shop '{disp_shop_name}'" if disp_shop_name else ""
        date_info = f" on {disp_date}" if disp_date else ""
        disp_unit_type = sn.unit_type if sn else (prev_disp[0].unit_type if prev_disp else None)
        return OutwardCheckSerialResponse(
            serial_number=clean_serial,
            case=0,
            case_name="blocked",
            badge="blocked",
            badge_label="Already Dispatched",
            message=f"Serial '{clean_serial}' has ALREADY been dispatched{shop_info}{date_info}. It cannot be scanned or dispatched again.",
            requires_confirmation=False,
            warning_duplicate_dispatch=True,
            is_dispatched=True,
            can_dispatch=False,
            is_blocked=True,
            is_matched=row is not None,
            registered_model_name=registered_model_display,
            current_status="dispatched",
            unit_type=disp_unit_type,
            last_dispatched_date=disp_date,
            last_dispatched_shop_name=disp_shop_name,
        )

    # Case 2: Not in system at all (old pre-go-live stock, not yet dispatched)
    if not row:
        return OutwardCheckSerialResponse(
            serial_number=clean_serial,
            case=2,
            case_name="unmatched",
            badge="unmatched",
            badge_label="Not in system, will be recorded",
            message="Not in system (pre-go-live stock). Will be recorded without error.",
            requires_confirmation=False,
            warning_duplicate_dispatch=False,
            is_dispatched=False,
            can_dispatch=True,
            is_blocked=False,
            is_matched=False,
        )

    sn, prod_name, prod_model, last_shop_name = row
    registered_model_display = f"{prod_name} ({prod_model})"

    # Case 4: Known, not dispatched, but belongs to a different model than the one selected
    if req.product_id is not None and sn.product_id != req.product_id:
        is_damaged = (sn.status == SerialStatus.damaged)
        dmg_prefix = "This item is damaged and " if is_damaged else ""
        return OutwardCheckSerialResponse(
            serial_number=clean_serial,
            case=4,
            case_name="model_mismatch",
            badge="warning",
            badge_label="Damaged & Model Warning" if is_damaged else "Model Warning",
            message=(
                f"{dmg_prefix}Serial is registered under '{registered_model_display}', not the selected model. "
                "Confirm to dispatch anyway (will be flagged for admin review)."
            ),
            requires_confirmation=True,
            warning_duplicate_dispatch=False,
            is_dispatched=False,
            can_dispatch=True,
            is_blocked=False,
            is_matched=False,
            is_damaged=is_damaged,
            registered_model_name=registered_model_display,
            registered_product_id=sn.product_id,
            current_status=sn.status.value,
            unit_type=sn.unit_type,
        )

    # Case 3: Known, same model, not dispatched, but status is NOT Available
    if sn.status != SerialStatus.available:
        is_damaged = (sn.status == SerialStatus.damaged)
        dmg_msg = (
            "This item is damaged. Are you sure you want to add?"
            if is_damaged
            else f"Serial is currently in status '{sn.status.value}'. Confirm to dispatch anyway (will be flagged for admin review)."
        )
        return OutwardCheckSerialResponse(
            serial_number=clean_serial,
            case=3,
            case_name="status_warning",
            badge="warning",
            badge_label="Damaged" if is_damaged else "Status Warning",
            message=dmg_msg,
            requires_confirmation=True,
            warning_duplicate_dispatch=False,
            is_dispatched=False,
            can_dispatch=True,
            is_blocked=False,
            is_matched=True,
            is_damaged=is_damaged,
            registered_model_name=registered_model_display,
            registered_product_id=sn.product_id,
            current_status=sn.status.value,
            unit_type=sn.unit_type,
            last_dispatched_shop_name=last_shop_name,
        )

    # Case 1: Known, Available, same model -> MATCHED!
    return OutwardCheckSerialResponse(
        serial_number=clean_serial,
        case=1,
        case_name="matched",
        badge="matched",
        badge_label="Matched",
        message="Available and matched to selected model.",
        requires_confirmation=False,
        warning_duplicate_dispatch=False,
        is_dispatched=False,
        can_dispatch=True,
        is_blocked=False,
        is_matched=True,
        is_damaged=False,
        registered_model_name=registered_model_display,
        registered_product_id=sn.product_id,
        current_status="available",
        unit_type=sn.unit_type,
    )


@router.post("/check-reference", response_model=OutwardCheckRefResponse)
async def check_reference(
    req: OutwardCheckRefRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> OutwardCheckRefResponse:
    """
    Soft warning: Checks if the same delivery reference has already been used
    for the same shop on the same day.
    """
    clean_ref = req.delivery_reference.strip()
    if not clean_ref or not req.shop_id:
        return OutwardCheckRefResponse(has_warning=False)

    existing = await db.execute(
        select(OutwardBatch).where(
            OutwardBatch.shop_id == req.shop_id,
            OutwardBatch.transaction_date == req.transaction_date,
            func.lower(OutwardBatch.delivery_reference) == clean_ref.lower(),
        )
    )
    if existing.first():
        return OutwardCheckRefResponse(
            has_warning=True,
            message=(
                f"Notice: Delivery reference '{clean_ref}' was already used for "
                f"this shop on {req.transaction_date}. You may still proceed if intentional."
            ),
        )

    return OutwardCheckRefResponse(has_warning=False)


@router.get("/check-serial", response_model=OutwardCheckSerialResponse)
async def check_serial_get(
    serial_number: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    product_id: Optional[str] = None,
    shop_id: Optional[str] = None,
) -> OutwardCheckSerialResponse:
    parsed_product_id: Optional[uuid.UUID] = None
    if product_id and product_id.strip():
        try:
            parsed_product_id = uuid.UUID(product_id.strip())
        except Exception:
            parsed_product_id = None

    parsed_shop_id: Optional[uuid.UUID] = None
    if shop_id and shop_id.strip():
        try:
            parsed_shop_id = uuid.UUID(shop_id.strip())
        except Exception:
            parsed_shop_id = None

    dummy_shop_id = parsed_shop_id or uuid.uuid4()
    req = OutwardCheckSerialRequest(product_id=parsed_product_id, shop_id=dummy_shop_id, serial_number=serial_number)
    return await check_serial(req=req, current_user=current_user, db=db)


@router.get("/check-reference", response_model=OutwardCheckRefResponse)
async def check_reference_get(
    reference: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    shop_id: Optional[str] = None,
) -> OutwardCheckRefResponse:
    parsed_shop_id: Optional[uuid.UUID] = None
    if shop_id and shop_id.strip():
        try:
            parsed_shop_id = uuid.UUID(shop_id.strip())
        except Exception:
            parsed_shop_id = None

    if not parsed_shop_id:
        return OutwardCheckRefResponse(has_warning=False)

    req = OutwardCheckRefRequest(shop_id=parsed_shop_id, delivery_reference=reference)
    return await check_reference(req=req, current_user=current_user, db=db)


@router.post("/batch", response_model=OutwardBatchResponse, status_code=status.HTTP_201_CREATED)
@router.post("/batches", response_model=OutwardBatchResponse, status_code=status.HTTP_201_CREATED)
async def create_outward_batch(
    req: OutwardBatchCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    x_device_id: Annotated[Optional[str], Header(alias="X-Device-Id")] = None,
) -> OutwardBatchResponse:
    """
    Record an outward dispatch batch inside a single atomic transaction.
    - Shop is mandatory.
    - Evaluates all 4 serial cases.
    - Rejects duplicate serials within the batch.
    - Rejects unconfirmed warning serials (cases 3 & 4 require confirmed_warning=True).
    - Decrements stock count atomically (floored at 0).
    - Writes OutwardBatch, OutwardLines, SerialHistory, and AuditLog.
    """
    # 1. Validate serials
    if not req.serials:
        raise HTTPException(status_code=400, detail="At least one serial number is required.")

    seen_serials = set()
    unit_map = req.unit_types or {}
    cleaned_items: list[tuple[str, bool, Optional[str]]] = []
    for item in req.serials:
        s_clean = item.serial_number.strip()
        if not s_clean:
            continue
        if s_clean in seen_serials:
            raise HTTPException(
                status_code=400,
                detail=f"Duplicate serial number in this batch: '{s_clean}'. Each serial must be unique.",
            )
        seen_serials.add(s_clean)
        u_type = item.unit_type or unit_map.get(s_clean)
        cleaned_items.append((s_clean, item.confirmed_warning, u_type))

    if not cleaned_items:
        raise HTTPException(status_code=400, detail="No valid serial numbers provided.")

    # 2. Check device if header present
    device = await get_current_device_optional(x_device_id=x_device_id, db=db)
    device_id = device.id if device else None

    # 3. Check Shop exists and is active
    shop = None
    if req.shop_id:
        shop_res = await db.execute(select(Shop).where(Shop.id == req.shop_id))
        shop = shop_res.scalar_one_or_none()

    if not shop and req.tally_voucher_id:
        tv_res = await db.execute(select(TallySalesVoucher).where(TallySalesVoucher.id == req.tally_voucher_id))
        tv = tv_res.scalar_one_or_none()
        if tv and tv.party_name:
            p_clean = tv.party_name.strip()
            s_res = await db.execute(select(Shop).where(func.lower(Shop.name) == func.lower(p_clean)))
            shop = s_res.scalar_one_or_none()
            if not shop:
                city_val = tv.state_name
                if not city_val and tv.address:
                    city_val = tv.address.split(",")[0][:90].strip()
                shop = Shop(
                    name=p_clean,
                    city=city_val or "Local",
                    address=tv.address,
                    state=tv.state_name,
                    source="TALLY",
                    is_active=True,
                )
                db.add(shop)
                await db.flush()

    if not shop and getattr(req, "shop_name", None):
        p_clean = req.shop_name.strip()
        s_res = await db.execute(select(Shop).where(func.lower(Shop.name) == func.lower(p_clean)))
        shop = s_res.scalar_one_or_none()
        if not shop:
            shop = Shop(
                name=p_clean,
                city="Local",
                source="TALLY",
                is_active=True,
            )
            db.add(shop)
            await db.flush()

    if not shop:
        raise HTTPException(status_code=404, detail="Selected shop not found.")
    if not shop.is_active:
        raise HTTPException(status_code=400, detail="Selected shop is deactivated.")

    # 4. Lock Product row
    product = None
    if req.product_id:
        prod_res = await db.execute(
            select(Product).where(Product.id == req.product_id).with_for_update()
        )
        product = prod_res.scalar_one_or_none()

    if not product:
        raise HTTPException(status_code=404, detail="Selected product not found.")
    if not product.is_active:
        raise HTTPException(status_code=400, detail="Selected product is deactivated.")

    # 5. Lock and query all matching SerialNumber rows
    serial_texts = [s for s, _, _ in cleaned_items]
    sn_query = (
        select(SerialNumber)
        .where(SerialNumber.serial_number.in_(serial_texts))
        .with_for_update()
    )
    sn_res = await db.execute(sn_query)
    sn_map: dict[str, SerialNumber] = {sn.serial_number: sn for sn in sn_res.scalars().all()}

    # 5b. If category has dual serials, ensure equal numbers of indoor and outdoor units
    cat_res = await db.execute(select(Category).where(Category.id == product.category_id))
    cat = cat_res.scalar_one_or_none()
    if cat and cat.has_dual_serial:
        def get_item_unit_type(s_text: str, u_type: Optional[str]) -> Optional[str]:
            if u_type:
                return u_type
            if req.unit_types and s_text in req.unit_types:
                return req.unit_types[s_text]
            if s_text in sn_map and sn_map[s_text].unit_type:
                return sn_map[s_text].unit_type
            return None

        indoor_count = sum(1 for s_text, _, u_type in cleaned_items if get_item_unit_type(s_text, u_type) == "indoor")
        outdoor_count = sum(1 for s_text, _, u_type in cleaned_items if get_item_unit_type(s_text, u_type) == "outdoor")
        if indoor_count != outdoor_count:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Indoor and Outdoor unit counts must match for dual-serial model '{product.name}'. "
                    f"Scanned: {indoor_count} Indoor unit(s), {outdoor_count} Outdoor unit(s). "
                    "Equal numbers of indoor and outdoor units are required to dispatch."
                ),
            )

    # 6. STRICT BLOCK: Check if any serial is currently dispatched
    for s_text, _, _ in cleaned_items:
        if s_text in sn_map and sn_map[s_text].status == SerialStatus.dispatched:
            raise HTTPException(
                status_code=400,
                detail=f"Serial '{s_text}' is currently marked as Dispatched. It cannot be dispatched again until returned.",
            )

    # For untracked serials (not in serial_numbers), check if previously dispatched and never returned
    untracked_serials = [s for s, _, _ in cleaned_items if s not in sn_map]
    if untracked_serials:
        existing_outward_res = await db.execute(
            select(OutwardLine.serial_text, Shop.name.label("shop_name"))
            .join(Shop, OutwardLine.shop_id == Shop.id)
            .where(
                OutwardLine.serial_text.in_(untracked_serials),
                OutwardLine.is_cancelled == False,
            )
        )
        already_disp_lines = existing_outward_res.all()
        if already_disp_lines:
            first_bad = already_disp_lines[0]
            raise HTTPException(
                status_code=400,
                detail=f"Serial '{first_bad.serial_text}' was already dispatched (to shop '{first_bad.shop_name}') and cannot be dispatched again under any circumstances.",
            )

    # 7. Pre-validate: ensure any case 3 or case 4 serial has confirmation
    for s_text, is_confirmed, _ in cleaned_items:
        if s_text in sn_map:
            sn = sn_map[s_text]
            if sn.product_id != product.id:
                if not is_confirmed:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Serial '{s_text}' is registered under a different model. "
                            "Staff confirmation is required to dispatch."
                        ),
                    )
            elif sn.status != SerialStatus.available:
                if not is_confirmed:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Serial '{s_text}' is currently in status '{sn.status.value}'. "
                            "Staff confirmation is required to dispatch."
                        ),
                    )

    resolved_ts, effective_tx_date = resolve_offline_timestamps(
        req.created_at, req.transaction_date, req.model_fields_set
    )
    ts_kwargs = {"created_at": resolved_ts} if resolved_ts else {}

    # 7. Create OutwardBatch
    batch = OutwardBatch(
        product_id=product.id,
        shop_id=shop.id,
        bill_number=req.bill_number.strip() if req.bill_number else None,
        delivery_reference=req.delivery_reference.strip() if req.delivery_reference else None,
        transaction_date=effective_tx_date,
        dispatched_by_user_id=current_user.id,
        device_id=device_id,
        quantity=len(cleaned_items),
        matched_count=0,
        unmatched_count=0,
        flagged_count=0,
        remarks=req.remarks.strip() if req.remarks else None,
        **ts_kwargs,
    )
    db.add(batch)
    await db.flush()

    line_responses: list[OutwardLineResponse] = []
    matched_cnt = 0
    unmatched_cnt = 0
    flagged_cnt = 0

    # 8. Process each serial
    for s_text, is_confirmed, u_type in cleaned_items:
        if s_text not in sn_map:
            # Case 2: Unmatched (old stock pre-go-live) -> NOT AN ERROR
            unmatched_cnt += 1
            line = OutwardLine(
                batch_id=batch.id,
                serial_text=s_text,
                serial_number_id=None,
                product_id=product.id,
                shop_id=shop.id,
                transaction_date=effective_tx_date,
                is_matched=False,
                is_flagged_for_review=False,
                flag_reason="Not matched to an inward record (pre-go-live stock)",
                unit_type=u_type,
                **ts_kwargs,
            )
            db.add(line)
            await db.flush()

            history = SerialHistory(
                serial_number_id=None,
                serial_text=s_text,
                action=HistoryAction.dispatched_unmatched,
                from_status=None,
                to_status=SerialStatus.dispatched,
                shop_id=shop.id,
                outward_batch_id=batch.id,
                is_matched=False,
                user_id=current_user.id,
                device_id=device_id,
                remarks=f"Dispatched (recorded only){f' [{u_type.capitalize()}]' if u_type else ''}",
                **ts_kwargs,
            )
            db.add(history)

            line_responses.append(
                OutwardLineResponse(
                    id=line.id,
                    serial_text=s_text,
                    serial_number_id=None,
                    is_matched=False,
                    is_flagged_for_review=False,
                    flag_reason=line.flag_reason,
                    unit_type=u_type,
                    status_label="Recorded only",
                )
            )

        else:
            sn = sn_map[s_text]
            old_status = sn.status

            if sn.product_id != product.id:
                # Case 4: Wrong model (flagged)
                flagged_cnt += 1
                sn.status = SerialStatus.dispatched
                sn.last_shop_id = shop.id
                if resolved_ts:
                    sn.updated_at = resolved_ts

                line = OutwardLine(
                    batch_id=batch.id,
                    serial_text=s_text,
                    serial_number_id=sn.id,
                    product_id=product.id,
                    shop_id=shop.id,
                    transaction_date=effective_tx_date,
                    is_matched=False,
                    is_flagged_for_review=True,
                    flag_reason=f"Registered under model ID {sn.product_id}",
                    unit_type=u_type or sn.unit_type,
                    **ts_kwargs,
                )
                db.add(line)
                await db.flush()

                history = SerialHistory(
                    serial_number_id=sn.id,
                    serial_text=s_text,
                    action=HistoryAction.dispatched_flagged,
                    from_status=old_status,
                    to_status=SerialStatus.dispatched,
                    shop_id=shop.id,
                    outward_batch_id=batch.id,
                    is_matched=False,
                    user_id=current_user.id,
                    device_id=device_id,
                    remarks="Dispatched with model mismatch warning (flagged for review)",
                    **ts_kwargs,
                )
                db.add(history)

                line_responses.append(
                    OutwardLineResponse(
                        id=line.id,
                        serial_text=s_text,
                        serial_number_id=sn.id,
                        is_matched=False,
                        is_flagged_for_review=True,
                        flag_reason=line.flag_reason,
                        unit_type=line.unit_type,
                        status_label="Flagged",
                    )
                )

            elif sn.status != SerialStatus.available:
                # Case 3: Wrong status (flagged)
                flagged_cnt += 1
                sn.status = SerialStatus.dispatched
                sn.last_shop_id = shop.id
                if resolved_ts:
                    sn.updated_at = resolved_ts

                line = OutwardLine(
                    batch_id=batch.id,
                    serial_text=s_text,
                    serial_number_id=sn.id,
                    product_id=product.id,
                    shop_id=shop.id,
                    transaction_date=effective_tx_date,
                    is_matched=False,
                    is_flagged_for_review=True,
                    flag_reason=f"Previous status was '{old_status.value}'",
                    unit_type=u_type or sn.unit_type,
                    **ts_kwargs,
                )
                db.add(line)
                await db.flush()

                history = SerialHistory(
                    serial_number_id=sn.id,
                    serial_text=s_text,
                    action=HistoryAction.dispatched_flagged,
                    from_status=old_status,
                    to_status=SerialStatus.dispatched,
                    shop_id=shop.id,
                    outward_batch_id=batch.id,
                    is_matched=False,
                    user_id=current_user.id,
                    device_id=device_id,
                    remarks=f"Dispatched with status conflict ('{old_status.value}')",
                    **ts_kwargs,
                )
                db.add(history)

                line_responses.append(
                    OutwardLineResponse(
                        id=line.id,
                        serial_text=s_text,
                        serial_number_id=sn.id,
                        is_matched=False,
                        is_flagged_for_review=True,
                        flag_reason=line.flag_reason,
                        unit_type=line.unit_type,
                        status_label="Flagged",
                    )
                )

            else:
                # Case 1: Matched!
                matched_cnt += 1
                sn.status = SerialStatus.dispatched
                sn.last_shop_id = shop.id
                if resolved_ts:
                    sn.updated_at = resolved_ts

                line = OutwardLine(
                    batch_id=batch.id,
                    serial_text=s_text,
                    serial_number_id=sn.id,
                    product_id=product.id,
                    shop_id=shop.id,
                    transaction_date=effective_tx_date,
                    is_matched=True,
                    is_flagged_for_review=False,
                    flag_reason=None,
                    unit_type=u_type or sn.unit_type,
                    **ts_kwargs,
                )
                db.add(line)
                await db.flush()

                history = SerialHistory(
                    serial_number_id=sn.id,
                    serial_text=s_text,
                    action=HistoryAction.dispatched_matched,
                    from_status=SerialStatus.available,
                    to_status=SerialStatus.dispatched,
                    shop_id=shop.id,
                    outward_batch_id=batch.id,
                    is_matched=True,
                    user_id=current_user.id,
                    device_id=device_id,
                    remarks=None,
                    **ts_kwargs,
                )
                db.add(history)

                line_responses.append(
                    OutwardLineResponse(
                        id=line.id,
                        serial_text=s_text,
                        serial_number_id=sn.id,
                        is_matched=True,
                        is_flagged_for_review=False,
                        flag_reason=None,
                        unit_type=line.unit_type,
                        status_label="Matched",
                    )
                )

    # 9. Update batch counts
    batch.matched_count = matched_cnt
    batch.unmatched_count = unmatched_cnt
    batch.flagged_count = flagged_cnt

    # 10. Update product stock: strictly based on inward scanned and matched outward scanned (never negative)
    matched_units_count = (matched_cnt // 2) if (cat and cat.has_dual_serial) else matched_cnt
    product.current_stock_qty = max(0, product.current_stock_qty - matched_units_count)

    # 11. Audit Log
    audit = AuditLog(
        user_id=current_user.id,
        device_id=device_id,
        action="OUTWARD_SUBMITTED",
        entity_type="outward_batch",
        entity_id=str(batch.id),
        details={
            "product_id": str(product.id),
            "shop_id": str(shop.id),
            "shop_name": shop.name,
            "quantity": len(cleaned_items),
            "matched_count": matched_cnt,
            "unmatched_count": unmatched_cnt,
            "flagged_count": flagged_cnt,
            "delivery_reference": batch.delivery_reference,
        },
        **ts_kwargs,
    )
    db.add(audit)

    # Auto-mark matching Tally Sales Voucher as processed
    vouchers_to_broadcast = []
    vouchers_to_mark = []

    if getattr(req, "tally_voucher_id", None):
        t_id_res = await db.execute(
            select(TallySalesVoucher).where(TallySalesVoucher.id == req.tally_voucher_id)
        )
        for vch in t_id_res.scalars().all():
            vouchers_to_mark.append(vch)

    if batch.bill_number:
        clean_bill_no = batch.bill_number.strip().lower()
        t_res = await db.execute(
            select(TallySalesVoucher).where(
                func.trim(func.lower(TallySalesVoucher.voucher_number)) == clean_bill_no
            )
        )
        for vch in t_res.scalars().all():
            if vch not in vouchers_to_mark:
                vouchers_to_mark.append(vch)

    for t_vch in vouchers_to_mark:
        if not t_vch.is_processed:
            t_vch.is_processed = True
            t_vch.processed_at = resolved_ts or datetime.now(timezone.utc)
            t_vch.processed_by_id = current_user.id
            t_vch.notes = f"Dispatched via GA STOCK Outward (Bill: {batch.bill_number or 'Direct'})"
            vouchers_to_broadcast.append(t_vch)

    await db.commit()
    await db.refresh(batch)

    for t_vch_to_broadcast in vouchers_to_broadcast:
        try:
            await ws_manager.broadcast("tally_bill_processed", {
                "id": str(t_vch_to_broadcast.id),
                "voucher_number": t_vch_to_broadcast.voucher_number,
                "is_processed": True,
            })
        except Exception:
            pass

    resp = OutwardBatchResponse(
        id=batch.id,
        product_id=product.id,
        product_name=product.name,
        brand=product.brand,
        model=product.model,
        shop_id=shop.id,
        shop_name=shop.name,
        shop_city=shop.city,
        bill_number=batch.bill_number,
        delivery_reference=batch.delivery_reference,
        transaction_date=batch.transaction_date,
        quantity=batch.quantity,
        matched_count=batch.matched_count,
        unmatched_count=batch.unmatched_count,
        flagged_count=batch.flagged_count,
        dispatched_by_user_id=current_user.id,
        dispatched_by_name=current_user.full_name,
        device_id=device_id,
        remarks=batch.remarks,
        created_at=batch.created_at,
        lines=line_responses,
    )

    await ws_manager.broadcast("stock_updated", {
        "type": "outward",
        "product_id": str(product.id),
        "current_stock_qty": product.current_stock_qty,
        "quantity": len(cleaned_items),
        "delivery_reference": batch.delivery_reference,
    })

    return resp


@router.post("/multi-batch", response_model=OutwardMultiBatchResponse, status_code=status.HTTP_201_CREATED)
async def create_outward_multi_batch(
    req: OutwardMultiBatchCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    x_device_id: Annotated[Optional[str], Header(alias="X-Device-Id")] = None,
) -> OutwardMultiBatchResponse:
    """
    Record an outward dispatch batch across multiple models inside a SINGLE atomic transaction.
    - All models and serials are verified and dispatched together.
    - If any validation fails or network disconnects mid-flight, nothing is committed.
    - Supports idempotency via client_request_id so retrying after a network failure returns the existing result without "already dispatched" error.
    """
    # 0. Idempotency check: if client_request_id was already successfully committed, return it
    if req.client_request_id:
        existing_log_res = await db.execute(
            select(AuditLog)
            .where(AuditLog.action == "OUTWARD_MULTI_BATCH")
            .order_by(AuditLog.created_at.desc())
            .limit(100)
        )
        for log in existing_log_res.scalars().all():
            if log.details and log.details.get("client_request_id") == req.client_request_id:
                batch_id_strs = log.details.get("batch_ids", [])
                if batch_id_strs:
                    b_uuids = [uuid.UUID(bid) for bid in batch_id_strs]
                    rows_res = await db.execute(
                        select(
                            OutwardBatch,
                            Product.name.label("product_name"),
                            Product.brand.label("product_brand"),
                            Product.model.label("product_model"),
                            Shop.name.label("shop_name"),
                            Shop.city.label("shop_city"),
                            User.full_name.label("dispatcher_name"),
                        )
                        .join(Product, OutwardBatch.product_id == Product.id)
                        .join(Shop, OutwardBatch.shop_id == Shop.id)
                        .join(User, OutwardBatch.dispatched_by_user_id == User.id)
                        .where(OutwardBatch.id.in_(b_uuids))
                        .order_by(OutwardBatch.created_at.asc())
                    )
                    cached_rows = rows_res.all()
                    cached_batch_ids = [b.id for b, _, _, _, _, _, _ in cached_rows]
                    cached_lines_res = await db.execute(
                        select(OutwardLine)
                        .where(OutwardLine.batch_id.in_(cached_batch_ids))
                        .order_by(OutwardLine.created_at.asc())
                    )
                    cached_lines = cached_lines_res.scalars().all()
                    lines_by_batch: dict[uuid.UUID, list[OutwardLineResponse]] = {}
                    for cl in cached_lines:
                        lbl = "Flagged" if cl.is_flagged_for_review else ("Matched" if cl.is_matched else "Recorded only")
                        lines_by_batch.setdefault(cl.batch_id, []).append(
                            OutwardLineResponse(
                                id=cl.id,
                                serial_text=cl.serial_text,
                                serial_number_id=cl.serial_number_id,
                                is_matched=cl.is_matched,
                                is_flagged_for_review=cl.is_flagged_for_review,
                                flag_reason=cl.flag_reason,
                                unit_type=cl.unit_type,
                                status_label=lbl,
                            )
                        )

                    cached_batch_responses = []
                    tot_u = 0
                    tot_m = 0
                    tot_unm = 0
                    tot_flg = 0
                    for b, p_name, p_brand, p_model, s_name, s_city, u_name in cached_rows:
                        tot_u += b.quantity
                        tot_m += b.matched_count
                        tot_unm += b.unmatched_count
                        tot_flg += b.flagged_count
                        cached_batch_responses.append(
                            OutwardBatchResponse(
                                id=b.id,
                                product_id=b.product_id,
                                product_name=p_name,
                                brand=p_brand,
                                model=p_model,
                                shop_id=b.shop_id,
                                shop_name=s_name,
                                shop_city=s_city,
                                bill_number=b.bill_number,
                                delivery_reference=b.delivery_reference,
                                transaction_date=b.transaction_date,
                                quantity=b.quantity,
                                matched_count=b.matched_count,
                                unmatched_count=b.unmatched_count,
                                flagged_count=b.flagged_count,
                                dispatched_by_user_id=b.dispatched_by_user_id,
                                dispatched_by_name=u_name,
                                device_id=b.device_id,
                                remarks=b.remarks,
                                created_at=b.created_at,
                                lines=lines_by_batch.get(b.id, []),
                            )
                        )
                    return OutwardMultiBatchResponse(
                        batches=cached_batch_responses,
                        total_units=tot_u,
                        total_matched=tot_m,
                        total_unmatched=tot_unm,
                        total_flagged=tot_flg,
                        bill_number=req.bill_number,
                        delivery_reference=req.delivery_reference,
                    )

    # 1. Validate items
    if not req.items:
        raise HTTPException(status_code=400, detail="At least one product batch item is required.")

    # 2. Check device if header present
    device = await get_current_device_optional(x_device_id=x_device_id, db=db)
    device_id = device.id if device else None

    # 3. Check Shop exists and is active
    shop = None
    if req.shop_id:
        shop_res = await db.execute(select(Shop).where(Shop.id == req.shop_id))
        shop = shop_res.scalar_one_or_none()

    if not shop and req.tally_voucher_id:
        tv_res = await db.execute(select(TallySalesVoucher).where(TallySalesVoucher.id == req.tally_voucher_id))
        tv = tv_res.scalar_one_or_none()
        if tv and tv.party_name:
            p_clean = tv.party_name.strip()
            s_res = await db.execute(select(Shop).where(func.lower(Shop.name) == func.lower(p_clean)))
            shop = s_res.scalar_one_or_none()
            if not shop:
                city_val = tv.state_name
                if not city_val and tv.address:
                    city_val = tv.address.split(",")[0][:90].strip()
                shop = Shop(
                    name=p_clean,
                    city=city_val or "Local",
                    address=tv.address,
                    state=tv.state_name,
                    source="TALLY",
                    is_active=True,
                )
                db.add(shop)
                await db.flush()

    if not shop and req.shop_name:
        p_clean = req.shop_name.strip()
        s_res = await db.execute(select(Shop).where(func.lower(Shop.name) == func.lower(p_clean)))
        shop = s_res.scalar_one_or_none()
        if not shop:
            shop = Shop(
                name=p_clean,
                city="Local",
                source="TALLY",
                is_active=True,
            )
            db.add(shop)
            await db.flush()

    if not shop:
        raise HTTPException(status_code=404, detail="Selected shop not found.")
    if not shop.is_active:
        raise HTTPException(status_code=400, detail="Selected shop is deactivated.")

    # 4. Check all serial numbers across all items for duplicates within the dispatch
    global_seen_serials: set[str] = set()
    cleaned_items_per_batch: list[tuple[uuid.UUID, list[tuple[str, bool, Optional[str]]]]] = []

    for item in req.items:
        # Resolve product_id if None or string fallback
        resolved_pid = item.product_id
        if not resolved_pid and item.product_model:
            m_res = await db.execute(select(Product).where(func.lower(Product.model) == func.lower(item.product_model.strip())))
            p_cand = m_res.scalars().first()
            if p_cand:
                resolved_pid = p_cand.id
        if not resolved_pid and item.product_name:
            n_res = await db.execute(select(Product).where(func.lower(Product.name) == func.lower(item.product_name.strip())))
            p_cand = n_res.scalars().first()
            if p_cand:
                resolved_pid = p_cand.id
        if not resolved_pid:
            first_p = (await db.execute(select(Product).where(Product.is_active == True))).scalars().first()
            if first_p:
                resolved_pid = first_p.id

        if not resolved_pid:
            raise HTTPException(status_code=400, detail="Could not resolve product model for outward dispatch.")

        unit_map = item.unit_types or {}
        batch_cleaned: list[tuple[str, bool, Optional[str]]] = []
        for s in item.serials:
            s_clean = s.serial_number.strip()
            if not s_clean:
                continue
            if s_clean in global_seen_serials:
                raise HTTPException(
                    status_code=400,
                    detail=f"Duplicate serial number in this dispatch: '{s_clean}'. Each serial must be unique across the entire dispatch.",
                )
            global_seen_serials.add(s_clean)
            u_type = s.unit_type or unit_map.get(s_clean)
            batch_cleaned.append((s_clean, s.confirmed_warning, u_type))

        if not batch_cleaned:
            raise HTTPException(
                status_code=400,
                detail=f"No valid serial numbers provided for model with ID {resolved_pid}.",
            )
        cleaned_items_per_batch.append((resolved_pid, batch_cleaned))

    if not global_seen_serials:
        raise HTTPException(status_code=400, detail="No valid serial numbers provided in dispatch.")

    # 5. Lock and query all Products
    product_ids = list({pid for pid, _ in cleaned_items_per_batch})
    prod_res = await db.execute(
        select(Product).where(Product.id.in_(product_ids)).with_for_update()
    )
    products_map = {p.id: p for p in prod_res.scalars().all()}
    for pid in product_ids:
        if pid not in products_map:
            raise HTTPException(status_code=404, detail=f"Product with ID {pid} not found.")
        if not products_map[pid].is_active:
            raise HTTPException(status_code=400, detail=f"Product '{products_map[pid].name}' is deactivated.")

    # 6. Fetch categories for dual-serial check
    cat_ids = list({p.category_id for p in products_map.values() if p.category_id})
    cat_res = await db.execute(select(Category).where(Category.id.in_(cat_ids)))
    categories_map = {c.id: c for c in cat_res.scalars().all()}

    # 7. Lock and query all matching SerialNumber rows
    sn_query = (
        select(SerialNumber)
        .where(SerialNumber.serial_number.in_(list(global_seen_serials)))
        .with_for_update()
    )
    sn_res = await db.execute(sn_query)
    sn_map: dict[str, SerialNumber] = {sn.serial_number: sn for sn in sn_res.scalars().all()}

    # 8. Dual serial validation
    for pid, batch_cleaned in cleaned_items_per_batch:
        prod = products_map[pid]
        cat = categories_map.get(prod.category_id)
        if cat and cat.has_dual_serial:
            def _get_u_type(s_txt: str, u_tp: Optional[str]) -> Optional[str]:
                if u_tp:
                    return u_tp
                if s_txt in sn_map and sn_map[s_txt].unit_type:
                    return sn_map[s_txt].unit_type
                return None

            in_cnt = sum(1 for s_txt, _, u_tp in batch_cleaned if _get_u_type(s_txt, u_tp) == "indoor")
            out_cnt = sum(1 for s_txt, _, u_tp in batch_cleaned if _get_u_type(s_txt, u_tp) == "outdoor")
            if in_cnt != out_cnt:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Indoor and Outdoor unit counts must match for dual-serial model '{prod.name}'. "
                        f"Scanned: {in_cnt} Indoor unit(s), {out_cnt} Outdoor unit(s)."
                    ),
                )

    # 9. STRICT BLOCK: Check if any serial is already marked as Dispatched
    for s_clean in global_seen_serials:
        if s_clean in sn_map and sn_map[s_clean].status == SerialStatus.dispatched:
            raise HTTPException(
                status_code=400,
                detail=f"Serial '{s_clean}' is currently marked as Dispatched. It cannot be dispatched again until returned.",
            )

    # For untracked serials, check if previously dispatched
    untracked_serials = [s for s in global_seen_serials if s not in sn_map]
    if untracked_serials:
        existing_outward_res = await db.execute(
            select(OutwardLine.serial_text, Shop.name.label("shop_name"))
            .join(Shop, OutwardLine.shop_id == Shop.id)
            .where(
                OutwardLine.serial_text.in_(untracked_serials),
                OutwardLine.is_cancelled == False,
            )
        )
        already_disp_lines = existing_outward_res.all()
        if already_disp_lines:
            first_bad = already_disp_lines[0]
            raise HTTPException(
                status_code=400,
                detail=f"Serial '{first_bad.serial_text}' was already dispatched (to shop '{first_bad.shop_name}') and cannot be dispatched again under any circumstances.",
            )

    # 10. Check confirmation for warning cases (3 & 4)
    for pid, batch_cleaned in cleaned_items_per_batch:
        prod = products_map[pid]
        for s_clean, is_confirmed, _ in batch_cleaned:
            if s_clean in sn_map:
                sn = sn_map[s_clean]
                if sn.product_id != prod.id:
                    if not is_confirmed:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Serial '{s_clean}' is registered under a different model. "
                                "Staff confirmation is required to dispatch."
                            ),
                        )
                elif sn.status != SerialStatus.available:
                    if not is_confirmed:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Serial '{s_clean}' is currently in status '{sn.status.value}'. "
                                "Staff confirmation is required to dispatch."
                            ),
                        )

    resolved_ts, effective_tx_date = resolve_offline_timestamps(
        req.created_at, req.transaction_date, req.model_fields_set
    )
    ts_kwargs = {"created_at": resolved_ts} if resolved_ts else {}

    # 11. Process and record all batches in this single atomic transaction
    created_batches: list[OutwardBatch] = []
    created_batch_responses: list[OutwardBatchResponse] = []
    total_units_dispatched = 0
    total_matched_all = 0
    total_unmatched_all = 0
    total_flagged_all = 0

    for pid, batch_cleaned in cleaned_items_per_batch:
        product = products_map[pid]
        cat = categories_map.get(product.category_id)

        batch = OutwardBatch(
            product_id=product.id,
            shop_id=shop.id,
            bill_number=req.bill_number.strip() if req.bill_number else None,
            delivery_reference=req.delivery_reference.strip() if req.delivery_reference else None,
            transaction_date=effective_tx_date,
            dispatched_by_user_id=current_user.id,
            device_id=device_id,
            quantity=len(batch_cleaned),
            matched_count=0,
            unmatched_count=0,
            flagged_count=0,
            remarks=req.remarks.strip() if req.remarks else None,
            **ts_kwargs,
        )
        db.add(batch)
        await db.flush()
        created_batches.append(batch)

        line_responses: list[OutwardLineResponse] = []
        matched_cnt = 0
        unmatched_cnt = 0
        flagged_cnt = 0

        for s_text, is_confirmed, u_type in batch_cleaned:
            if s_text not in sn_map:
                # Case 2: Unmatched
                unmatched_cnt += 1
                line = OutwardLine(
                    batch_id=batch.id,
                    serial_text=s_text,
                    serial_number_id=None,
                    product_id=product.id,
                    shop_id=shop.id,
                    transaction_date=effective_tx_date,
                    is_matched=False,
                    is_flagged_for_review=False,
                    flag_reason="Not matched to an inward record (pre-go-live stock)",
                    unit_type=u_type,
                    **ts_kwargs,
                )
                db.add(line)
                await db.flush()

                history = SerialHistory(
                    serial_number_id=None,
                    serial_text=s_text,
                    action=HistoryAction.dispatched_unmatched,
                    from_status=None,
                    to_status=SerialStatus.dispatched,
                    shop_id=shop.id,
                    outward_batch_id=batch.id,
                    is_matched=False,
                    user_id=current_user.id,
                    device_id=device_id,
                    remarks=f"Dispatched (recorded only){f' [{u_type.capitalize()}]' if u_type else ''}",
                    **ts_kwargs,
                )
                db.add(history)

                line_responses.append(
                    OutwardLineResponse(
                        id=line.id,
                        serial_text=s_text,
                        serial_number_id=None,
                        is_matched=False,
                        is_flagged_for_review=False,
                        flag_reason=line.flag_reason,
                        unit_type=u_type,
                        status_label="Recorded only",
                    )
                )
            else:
                sn = sn_map[s_text]
                old_status = sn.status

                if sn.product_id != product.id:
                    # Case 4: Wrong model
                    flagged_cnt += 1
                    sn.status = SerialStatus.dispatched
                    sn.last_shop_id = shop.id
                    if resolved_ts:
                        sn.updated_at = resolved_ts

                    line = OutwardLine(
                        batch_id=batch.id,
                        serial_text=s_text,
                        serial_number_id=sn.id,
                        product_id=product.id,
                        shop_id=shop.id,
                        transaction_date=effective_tx_date,
                        is_matched=False,
                        is_flagged_for_review=True,
                        flag_reason=f"Registered under model ID {sn.product_id}",
                        unit_type=u_type or sn.unit_type,
                        **ts_kwargs,
                    )
                    db.add(line)
                    await db.flush()

                    history = SerialHistory(
                        serial_number_id=sn.id,
                        serial_text=s_text,
                        action=HistoryAction.dispatched_flagged,
                        from_status=old_status,
                        to_status=SerialStatus.dispatched,
                        shop_id=shop.id,
                        outward_batch_id=batch.id,
                        is_matched=False,
                        user_id=current_user.id,
                        device_id=device_id,
                        remarks="Dispatched with model mismatch warning (flagged for review)",
                        **ts_kwargs,
                    )
                    db.add(history)

                    line_responses.append(
                        OutwardLineResponse(
                            id=line.id,
                            serial_text=s_text,
                            serial_number_id=sn.id,
                            is_matched=False,
                            is_flagged_for_review=True,
                            flag_reason=line.flag_reason,
                            unit_type=line.unit_type,
                            status_label="Flagged",
                        )
                    )
                elif sn.status != SerialStatus.available:
                    # Case 3: Wrong status
                    flagged_cnt += 1
                    sn.status = SerialStatus.dispatched
                    sn.last_shop_id = shop.id
                    if resolved_ts:
                        sn.updated_at = resolved_ts

                    line = OutwardLine(
                        batch_id=batch.id,
                        serial_text=s_text,
                        serial_number_id=sn.id,
                        product_id=product.id,
                        shop_id=shop.id,
                        transaction_date=effective_tx_date,
                        is_matched=False,
                        is_flagged_for_review=True,
                        flag_reason=f"Previous status was '{old_status.value}'",
                        unit_type=u_type or sn.unit_type,
                        **ts_kwargs,
                    )
                    db.add(line)
                    await db.flush()

                    history = SerialHistory(
                        serial_number_id=sn.id,
                        serial_text=s_text,
                        action=HistoryAction.dispatched_flagged,
                        from_status=old_status,
                        to_status=SerialStatus.dispatched,
                        shop_id=shop.id,
                        outward_batch_id=batch.id,
                        is_matched=False,
                        user_id=current_user.id,
                        device_id=device_id,
                        remarks=f"Dispatched with status conflict ('{old_status.value}')",
                        **ts_kwargs,
                    )
                    db.add(history)

                    line_responses.append(
                        OutwardLineResponse(
                            id=line.id,
                            serial_text=s_text,
                            serial_number_id=sn.id,
                            is_matched=False,
                            is_flagged_for_review=True,
                            flag_reason=line.flag_reason,
                            unit_type=line.unit_type,
                            status_label="Flagged",
                        )
                    )
                else:
                    # Case 1: Matched
                    matched_cnt += 1
                    sn.status = SerialStatus.dispatched
                    sn.last_shop_id = shop.id
                    if resolved_ts:
                        sn.updated_at = resolved_ts

                    line = OutwardLine(
                        batch_id=batch.id,
                        serial_text=s_text,
                        serial_number_id=sn.id,
                        product_id=product.id,
                        shop_id=shop.id,
                        transaction_date=effective_tx_date,
                        is_matched=True,
                        is_flagged_for_review=False,
                        flag_reason=None,
                        unit_type=u_type or sn.unit_type,
                        **ts_kwargs,
                    )
                    db.add(line)
                    await db.flush()

                    history = SerialHistory(
                        serial_number_id=sn.id,
                        serial_text=s_text,
                        action=HistoryAction.dispatched_matched,
                        from_status=SerialStatus.available,
                        to_status=SerialStatus.dispatched,
                        shop_id=shop.id,
                        outward_batch_id=batch.id,
                        is_matched=True,
                        user_id=current_user.id,
                        device_id=device_id,
                        remarks=None,
                        **ts_kwargs,
                    )
                    db.add(history)

                    line_responses.append(
                        OutwardLineResponse(
                            id=line.id,
                            serial_text=s_text,
                            serial_number_id=sn.id,
                            is_matched=True,
                            is_flagged_for_review=False,
                            flag_reason=None,
                            unit_type=line.unit_type,
                            status_label="Matched",
                        )
                    )

        batch.matched_count = matched_cnt
        batch.unmatched_count = unmatched_cnt
        batch.flagged_count = flagged_cnt

        matched_units_count = (matched_cnt // 2) if (cat and cat.has_dual_serial) else matched_cnt
        product.current_stock_qty = max(0, product.current_stock_qty - matched_units_count)

        total_units_dispatched += len(batch_cleaned)
        total_matched_all += matched_cnt
        total_unmatched_all += unmatched_cnt
        total_flagged_all += flagged_cnt

        created_batch_responses.append(
            OutwardBatchResponse(
                id=batch.id,
                product_id=product.id,
                product_name=product.name,
                brand=product.brand,
                model=product.model,
                shop_id=shop.id,
                shop_name=shop.name,
                shop_city=shop.city,
                bill_number=batch.bill_number,
                delivery_reference=batch.delivery_reference,
                transaction_date=batch.transaction_date,
                quantity=batch.quantity,
                matched_count=batch.matched_count,
                unmatched_count=batch.unmatched_count,
                flagged_count=batch.flagged_count,
                dispatched_by_user_id=current_user.id,
                dispatched_by_name=current_user.full_name,
                device_id=device_id,
                remarks=batch.remarks,
                created_at=batch.created_at,
                lines=line_responses,
            )
        )

    # 12. Create Audit Log for entire multi-batch
    batch_ids_str = [str(b.id) for b in created_batches]
    audit = AuditLog(
        user_id=current_user.id,
        device_id=device_id,
        action="OUTWARD_MULTI_BATCH",
        entity_type="outward_batch",
        entity_id=batch_ids_str[0] if batch_ids_str else None,
        details={
            "client_request_id": req.client_request_id,
            "batch_ids": batch_ids_str,
            "shop_id": str(shop.id),
            "shop_name": shop.name,
            "total_units": total_units_dispatched,
            "total_batches": len(created_batches),
            "delivery_reference": req.delivery_reference,
            "bill_number": req.bill_number,
        },
        **ts_kwargs,
    )
    db.add(audit)

    # Auto-mark matching Tally Sales Voucher as processed
    vouchers_to_broadcast = []
    vouchers_to_mark = []

    if getattr(req, "tally_voucher_id", None):
        t_id_res = await db.execute(
            select(TallySalesVoucher).where(TallySalesVoucher.id == req.tally_voucher_id)
        )
        for vch in t_id_res.scalars().all():
            vouchers_to_mark.append(vch)

    if req.bill_number and req.bill_number.strip():
        clean_bill_no = req.bill_number.strip().lower()
        t_res = await db.execute(
            select(TallySalesVoucher).where(
                func.trim(func.lower(TallySalesVoucher.voucher_number)) == clean_bill_no
            )
        )
        for vch in t_res.scalars().all():
            if vch not in vouchers_to_mark:
                vouchers_to_mark.append(vch)

    for t_vch in vouchers_to_mark:
        if not t_vch.is_processed:
            t_vch.is_processed = True
            t_vch.processed_at = resolved_ts or datetime.now(timezone.utc)
            t_vch.processed_by_id = current_user.id
            t_vch.notes = f"Dispatched via GA STOCK Outward (Bill: {req.bill_number or 'Direct'})"
            vouchers_to_broadcast.append(t_vch)

    # 13. Single Atomic Commit
    await db.commit()

    for t_vch_to_broadcast in vouchers_to_broadcast:
        try:
            await ws_manager.broadcast("tally_bill_processed", {
                "id": str(t_vch_to_broadcast.id),
                "voucher_number": t_vch_to_broadcast.voucher_number,
                "is_processed": True,
            })
        except Exception:
            pass

    # 14. Broadcast WebSockets
    for pid in product_ids:
        p = products_map[pid]
        await ws_manager.broadcast("stock_updated", {
            "type": "outward",
            "product_id": str(p.id),
            "current_stock_qty": p.current_stock_qty,
            "delivery_reference": req.delivery_reference,
        })

    return OutwardMultiBatchResponse(
        batches=created_batch_responses,
        total_units=total_units_dispatched,
        total_matched=total_matched_all,
        total_unmatched=total_unmatched_all,
        total_flagged=total_flagged_all,
        bill_number=req.bill_number,
        delivery_reference=req.delivery_reference,
    )


@router.get("/batches", response_model=list[OutwardBatchResponse])
async def list_outward_batches(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    shop_id: Optional[uuid.UUID] = Query(None, description="Filter by shop"),
    product_id: Optional[uuid.UUID] = Query(None, description="Filter by product"),
    bill_number: Optional[str] = Query(None, description="Filter by bill number"),
    date_from: Optional[date] = Query(None, description="Filter from date"),
    date_to: Optional[date] = Query(None, description="Filter to date"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> list[OutwardBatchResponse]:
    """
    List outward batches with product, shop, and dispatcher details.
    """
    query = (
        select(
            OutwardBatch,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
            Shop.name.label("shop_name"),
            Shop.city.label("shop_city"),
            User.full_name.label("dispatcher_name"),
        )
        .join(Product, OutwardBatch.product_id == Product.id)
        .join(Shop, OutwardBatch.shop_id == Shop.id)
        .join(User, OutwardBatch.dispatched_by_user_id == User.id)
        .order_by(OutwardBatch.transaction_date.desc(), OutwardBatch.created_at.desc())
        .limit(limit)
        .offset(offset)
    )

    if shop_id:
        query = query.where(OutwardBatch.shop_id == shop_id)
    if product_id:
        query = query.where(OutwardBatch.product_id == product_id)
    if bill_number:
        query = query.where(OutwardBatch.bill_number.ilike(f"%{bill_number.strip()}%"))
    if date_from:
        query = query.where(OutwardBatch.transaction_date >= date_from)
    if date_to:
        query = query.where(OutwardBatch.transaction_date <= date_to)

    result = await db.execute(query)
    rows = result.all()

    responses = []
    for b, p_name, p_brand, p_model, s_name, s_city, u_name in rows:
        responses.append(
            OutwardBatchResponse(
                id=b.id,
                product_id=b.product_id,
                product_name=p_name,
                brand=p_brand,
                model=p_model,
                shop_id=b.shop_id,
                shop_name=s_name,
                shop_city=s_city,
                bill_number=b.bill_number,
                delivery_reference=b.delivery_reference,
                transaction_date=b.transaction_date,
                quantity=b.quantity,
                matched_count=b.matched_count,
                unmatched_count=b.unmatched_count,
                flagged_count=b.flagged_count,
                dispatched_by_user_id=b.dispatched_by_user_id,
                dispatched_by_name=u_name,
                device_id=b.device_id,
                remarks=b.remarks,
                created_at=b.created_at,
                lines=[],
            )
        )
    return responses


@router.get("/batches/{batch_id}", response_model=OutwardBatchResponse)
async def get_outward_batch(
    batch_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> OutwardBatchResponse:
    """
    Get a single outward batch with its full list of scanned lines.
    """
    query = (
        select(
            OutwardBatch,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
            Shop.name.label("shop_name"),
            Shop.city.label("shop_city"),
            User.full_name.label("dispatcher_name"),
        )
        .join(Product, OutwardBatch.product_id == Product.id)
        .join(Shop, OutwardBatch.shop_id == Shop.id)
        .join(User, OutwardBatch.dispatched_by_user_id == User.id)
        .where(OutwardBatch.id == batch_id)
    )
    result = await db.execute(query)
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Outward batch not found.")

    b, p_name, p_brand, p_model, s_name, s_city, u_name = row

    # Fetch lines
    lines_res = await db.execute(
        select(OutwardLine)
        .where(OutwardLine.batch_id == batch_id)
        .order_by(OutwardLine.created_at.asc())
    )
    lines_db = lines_res.scalars().all()

    line_items = []
    for l in lines_db:
        label = "Flagged" if l.is_flagged_for_review else ("Matched" if l.is_matched else "Recorded only")
        line_items.append(
            OutwardLineResponse(
                id=l.id,
                serial_text=l.serial_text,
                serial_number_id=l.serial_number_id,
                is_matched=l.is_matched,
                is_flagged_for_review=l.is_flagged_for_review,
                flag_reason=l.flag_reason,
                unit_type=l.unit_type,
                status_label=label,
            )
        )

    return OutwardBatchResponse(
        id=b.id,
        product_id=b.product_id,
        product_name=p_name,
        brand=p_brand,
        model=p_model,
        shop_id=b.shop_id,
        shop_name=s_name,
        shop_city=s_city,
        bill_number=b.bill_number,
        delivery_reference=b.delivery_reference,
        transaction_date=b.transaction_date,
        quantity=b.quantity,
        matched_count=b.matched_count,
        unmatched_count=b.unmatched_count,
        flagged_count=b.flagged_count,
        dispatched_by_user_id=b.dispatched_by_user_id,
        dispatched_by_name=u_name,
        device_id=b.device_id,
        remarks=b.remarks,
        created_at=b.created_at,
        lines=line_items,
    )


@router.get("/bills", response_model=list[BillListItem])
async def list_outward_bills(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    search: Optional[str] = Query(None, description="Search by bill number or shop name"),
    shop_id: Optional[uuid.UUID] = Query(None, description="Filter by shop"),
    date_from: Optional[date] = Query(None, description="Filter from date"),
    date_to: Optional[date] = Query(None, description="Filter to date"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> list[BillListItem]:
    """
    List outward dispatches aggregated by Bill Number.
    Allows viewing all models/batches dispatched together under one invoice or bill.
    """
    Canceller = aliased(User)
    query = (
        select(
            OutwardBatch,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
            Shop,
            User.full_name.label("dispatcher_name"),
            Canceller.full_name.label("canceller_name"),
        )
        .join(Product, OutwardBatch.product_id == Product.id)
        .join(Shop, OutwardBatch.shop_id == Shop.id)
        .join(User, OutwardBatch.dispatched_by_user_id == User.id)
        .outerjoin(Canceller, OutwardBatch.cancelled_by_user_id == Canceller.id)
        .order_by(OutwardBatch.transaction_date.desc(), OutwardBatch.created_at.desc())
    )

    if search:
        s = f"%{search.strip()}%"
        query = query.where(
            (OutwardBatch.bill_number.ilike(s))
            | (Shop.name.ilike(s))
            | (Shop.city.ilike(s))
            | (Shop.gstin.ilike(s))
            | (OutwardBatch.delivery_reference.ilike(s))
        )
    if shop_id:
        query = query.where(OutwardBatch.shop_id == shop_id)
    if date_from:
        query = query.where(OutwardBatch.transaction_date >= date_from)
    if date_to:
        query = query.where(OutwardBatch.transaction_date <= date_to)

    result = await db.execute(query)
    rows = result.all()

    # Group batches by bill_number and status (separate active vs cancelled)
    bills_map: dict[str, dict] = {}
    for b, p_name, p_brand, p_model, shop, u_name, c_name in rows:
        if b.bill_number and b.bill_number.strip():
            b_norm = b.bill_number.strip().upper()
        elif b.delivery_reference and b.delivery_reference.strip():
            b_norm = f"REF-{b.delivery_reference.strip().upper()}"
        else:
            b_norm = f"NO-BILL-{str(b.id)[:8]}"

        if b.is_cancelled:
            # Differentiate cancelled bills from active ones, and if the same bill number was cancelled multiple times,
            # group by cancellation timestamp (or batch creation date if cancelled_at is null)
            c_tag = b.cancelled_at.strftime("%Y%m%d%H%M%S") if b.cancelled_at else (b.created_at.strftime("%Y%m%d%H%M%S") if b.created_at else str(b.id)[:8])
            b_key = f"{b_norm}::CANCELLED::{c_tag}"
        else:
            b_key = f"{b_norm}::ACTIVE"

        if b_key not in bills_map:
            raw_b_num = (b.bill_number or "").strip()
            raw_del_ref = (b.delivery_reference or "").strip()
            is_ref_bill_no = raw_del_ref.lower().startswith("tally:") or (raw_del_ref.lower() == raw_b_num.lower())
            v_num_clean = raw_del_ref if raw_del_ref and not is_ref_bill_no else None
            del_ref_clean = raw_del_ref if raw_del_ref and not is_ref_bill_no else None

            bills_map[b_key] = {
                "bill_number": b.bill_number or f"REF-{b.delivery_reference or str(b.id)[:8]}",
                "shop_id": b.shop_id,
                "shop_name": shop.name,
                "shop_city": shop.city,
                "shop_gstin": shop.gstin,
                "shop_address": shop.address,
                "shop_state": shop.state,
                "shop_phone": shop.phone,
                "vehicle_number": v_num_clean,
                "transporter_name": None,
                "delivery_note": None,
                "destination": shop.city,
                "transaction_date": b.transaction_date,
                "created_at": b.created_at,
                "dispatched_by_name": u_name,
                "delivery_reference": del_ref_clean,
                "remarks": b.remarks,
                "total_units": 0,
                "total_batches": 0,
                "is_cancelled": b.is_cancelled,
                "cancelled_at": b.cancelled_at,
                "cancelled_by_name": c_name if b.is_cancelled else None,
                "cancel_reason": b.cancel_reason,
                "models_summary": [],
            }
        item = bills_map[b_key]
        item["total_units"] += b.quantity
        item["total_batches"] += 1
        if b.is_cancelled:
            item["is_cancelled"] = True
            if b.cancelled_at and not item["cancelled_at"]:
                item["cancelled_at"] = b.cancelled_at
            if c_name and not item["cancelled_by_name"]:
                item["cancelled_by_name"] = c_name
            if b.cancel_reason and not item["cancel_reason"]:
                item["cancel_reason"] = b.cancel_reason

        summary_str = f"{p_brand} {p_model} ({b.quantity}u)"
        if summary_str not in item["models_summary"]:
            item["models_summary"].append(summary_str)

    bill_list = [BillListItem(**data) for data in bills_map.values()]
    return bill_list[offset : offset + limit]


@router.get("/bills/paginated", response_model=PaginatedBillsResponse)
async def list_outward_bills_paginated(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    search: Optional[str] = Query(None, description="Search by bill number or shop name"),
    shop_id: Optional[uuid.UUID] = Query(None, description="Filter by shop"),
    date_from: Optional[date] = Query(None, description="Filter from date"),
    date_to: Optional[date] = Query(None, description="Filter to date"),
    status: Optional[str] = Query(None, description="Filter by status: all, active, cancelled"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> PaginatedBillsResponse:
    """
    Paginated outward dispatches aggregated by Bill Number with counts.
    Supports both paginated clients and backwards compatibility.
    """
    Canceller = aliased(User)
    query = (
        select(
            OutwardBatch,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
            Shop,
            User.full_name.label("dispatcher_name"),
            Canceller.full_name.label("canceller_name"),
        )
        .join(Product, OutwardBatch.product_id == Product.id)
        .join(Shop, OutwardBatch.shop_id == Shop.id)
        .join(User, OutwardBatch.dispatched_by_user_id == User.id)
        .outerjoin(Canceller, OutwardBatch.cancelled_by_user_id == Canceller.id)
        .order_by(OutwardBatch.transaction_date.desc(), OutwardBatch.created_at.desc())
    )

    if search:
        s = f"%{search.strip()}%"
        query = query.where(
            (OutwardBatch.bill_number.ilike(s))
            | (Shop.name.ilike(s))
            | (Shop.city.ilike(s))
            | (Shop.gstin.ilike(s))
            | (OutwardBatch.delivery_reference.ilike(s))
        )
    if shop_id:
        query = query.where(OutwardBatch.shop_id == shop_id)
    if date_from:
        query = query.where(OutwardBatch.transaction_date >= date_from)
    if date_to:
        query = query.where(OutwardBatch.transaction_date <= date_to)

    result = await db.execute(query)
    rows = result.all()

    bills_map: dict[str, dict] = {}
    for b, p_name, p_brand, p_model, shop, u_name, c_name in rows:
        if b.bill_number and b.bill_number.strip():
            b_norm = b.bill_number.strip().upper()
        elif b.delivery_reference and b.delivery_reference.strip():
            b_norm = f"REF-{b.delivery_reference.strip().upper()}"
        else:
            b_norm = f"NO-BILL-{str(b.id)[:8]}"

        if b.is_cancelled:
            c_tag = b.cancelled_at.strftime("%Y%m%d%H%M%S") if b.cancelled_at else (b.created_at.strftime("%Y%m%d%H%M%S") if b.created_at else str(b.id)[:8])
            b_key = f"{b_norm}::CANCELLED::{c_tag}"
        else:
            b_key = f"{b_norm}::ACTIVE"

        if b_key not in bills_map:
            raw_b_num = (b.bill_number or "").strip()
            raw_del_ref = (b.delivery_reference or "").strip()
            is_ref_bill_no = raw_del_ref.lower().startswith("tally:") or (raw_del_ref.lower() == raw_b_num.lower())
            v_num_clean = raw_del_ref if raw_del_ref and not is_ref_bill_no else None
            del_ref_clean = raw_del_ref if raw_del_ref and not is_ref_bill_no else None

            bills_map[b_key] = {
                "bill_number": b.bill_number or f"REF-{b.delivery_reference or str(b.id)[:8]}",
                "shop_id": b.shop_id,
                "shop_name": shop.name,
                "shop_city": shop.city,
                "shop_gstin": shop.gstin,
                "shop_address": shop.address,
                "shop_state": shop.state,
                "shop_phone": shop.phone,
                "vehicle_number": v_num_clean,
                "transporter_name": None,
                "delivery_note": None,
                "destination": shop.city,
                "transaction_date": b.transaction_date,
                "created_at": b.created_at,
                "dispatched_by_name": u_name,
                "delivery_reference": del_ref_clean,
                "remarks": b.remarks,
                "total_units": 0,
                "total_batches": 0,
                "is_cancelled": b.is_cancelled,
                "cancelled_at": b.cancelled_at,
                "cancelled_by_name": c_name if b.is_cancelled else None,
                "cancel_reason": b.cancel_reason,
                "models_summary": [],
            }
        item = bills_map[b_key]
        item["total_units"] += b.quantity
        item["total_batches"] += 1
        if b.is_cancelled:
            item["is_cancelled"] = True
            if b.cancelled_at and not item["cancelled_at"]:
                item["cancelled_at"] = b.cancelled_at
            if c_name and not item["cancelled_by_name"]:
                item["cancelled_by_name"] = c_name
            if b.cancel_reason and not item["cancel_reason"]:
                item["cancel_reason"] = b.cancel_reason

        summary_str = f"{p_brand} {p_model} ({b.quantity}u)"
        if summary_str not in item["models_summary"]:
            item["models_summary"].append(summary_str)

    all_items = [BillListItem(**data) for data in bills_map.values()]
    total_all = len(all_items)
    total_active = len([b for b in all_items if not b.is_cancelled])
    total_cancelled = len([b for b in all_items if b.is_cancelled])

    filtered = all_items
    if status == "active":
        filtered = [b for b in all_items if not b.is_cancelled]
    elif status == "cancelled":
        filtered = [b for b in all_items if b.is_cancelled]

    total = len(filtered)
    paged = filtered[offset : offset + limit]

    return PaginatedBillsResponse(
        items=paged,
        total=total,
        total_all=total_all,
        total_active=total_active,
        total_cancelled=total_cancelled,
    )


@router.get("/bills/{bill_number:path}", response_model=BillDetailResponse)
async def get_outward_bill_detail(
    bill_number: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    cancelled: Optional[bool] = Query(None, description="Filter by active (false) or cancelled (true) bill"),
    status: Optional[str] = Query(None, description="Alternative filter: 'active' or 'cancelled'"),
) -> BillDetailResponse:
    """
    Get all batches and scanned serial lines associated with a specific Bill Number.
    Supports filtering by active vs cancelled when a bill number was re-used.
    """
    clean_b_num = bill_number.strip()
    clean_ref = clean_b_num[4:].strip() if clean_b_num.upper().startswith("REF-") else clean_b_num
    Canceller = aliased(User)
    query = (
        select(
            OutwardBatch,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
            Shop,
            User.full_name.label("dispatcher_name"),
            Canceller.full_name.label("canceller_name"),
        )
        .join(Product, OutwardBatch.product_id == Product.id)
        .join(Shop, OutwardBatch.shop_id == Shop.id)
        .join(User, OutwardBatch.dispatched_by_user_id == User.id)
        .outerjoin(Canceller, OutwardBatch.cancelled_by_user_id == Canceller.id)
        .where(
            (func.lower(OutwardBatch.bill_number) == clean_b_num.lower())
            | (func.lower(OutwardBatch.delivery_reference) == clean_b_num.lower())
            | (func.lower(OutwardBatch.delivery_reference) == clean_ref.lower())
        )
        .order_by(OutwardBatch.created_at.asc())
    )
    result = await db.execute(query)
    rows = result.all()
    if not rows:
        raise HTTPException(status_code=404, detail=f"Bill '{bill_number}' not found.")

    target_cancelled: Optional[bool] = None
    if cancelled is not None:
        target_cancelled = cancelled
    elif status:
        if status.lower() == "cancelled":
            target_cancelled = True
        elif status.lower() == "active":
            target_cancelled = False

    if target_cancelled is True:
        rows = [r for r in rows if r[0].is_cancelled]
        if not rows:
            raise HTTPException(status_code=404, detail=f"Cancelled bill '{bill_number}' not found.")
        latest_c_at = max((r[0].cancelled_at or r[0].created_at for r in rows), default=None)
        if latest_c_at:
            rows = [r for r in rows if (r[0].cancelled_at or r[0].created_at) == latest_c_at]
    elif target_cancelled is False:
        rows = [r for r in rows if not r[0].is_cancelled]
        if not rows:
            raise HTTPException(status_code=404, detail=f"Active bill '{bill_number}' not found.")
    else:
        # Default: if active batches exist for this bill number, return active bill; otherwise return the latest cancelled bill
        active_rows = [r for r in rows if not r[0].is_cancelled]
        if active_rows:
            rows = active_rows
        else:
            latest_c_at = max((r[0].cancelled_at or r[0].created_at for r in rows), default=None)
            if latest_c_at:
                rows = [r for r in rows if (r[0].cancelled_at or r[0].created_at) == latest_c_at]

    first_b, _, _, _, shop, u_name, c_name = rows[0]

    # Look up corresponding Tally sales voucher for transport/vehicle details if linked
    tally_v_res = await db.execute(
        select(TallySalesVoucher).where(
            func.lower(TallySalesVoucher.voucher_number) == clean_b_num.lower()
        )
    )
    tally_v = tally_v_res.scalars().first()

    # Extract vehicle number: prioritize mobile dispatch input (delivery_reference) if provided and valid,
    # otherwise fall back to Tally voucher vehicle_number
    v_num = None
    clean_del_ref = None
    if first_b.delivery_reference:
        raw_ref = first_b.delivery_reference.strip()
        is_ref_bill_no = raw_ref.lower().startswith("tally:") or (raw_ref.lower() == clean_b_num.lower())
        if not is_ref_bill_no and raw_ref:
            clean_del_ref = raw_ref
            v_num = raw_ref

    if not v_num and tally_v and tally_v.vehicle_number:
        v_num = tally_v.vehicle_number

    t_name = tally_v.transporter_name if tally_v else None
    d_note = tally_v.delivery_note if tally_v else None
    dest = (tally_v.destination if tally_v and tally_v.destination else None) or shop.city

    s_gstin = shop.gstin or (tally_v.raw_metadata.get("party_gstin") if tally_v and tally_v.raw_metadata else None)
    s_addr = shop.address or (tally_v.address if tally_v else None)
    s_state = shop.state or (tally_v.state_name if tally_v else None)
    s_pincode = shop.pincode or (tally_v.raw_metadata.get("pincode") if tally_v and tally_v.raw_metadata else None)
    s_phone = shop.phone
    s_contact = shop.contact_person

    batch_ids = [b.id for b, _, _, _, _, _, _ in rows]
    lines_res = await db.execute(
        select(OutwardLine)
        .where(OutwardLine.batch_id.in_(batch_ids))
        .order_by(OutwardLine.created_at.asc())
    )
    all_lines = lines_res.scalars().all()
    lines_by_batch: dict[uuid.UUID, list[OutwardLineResponse]] = {}
    for l in all_lines:
        lbl = "Flagged" if l.is_flagged_for_review else ("Matched" if l.is_matched else "Recorded only")
        lines_by_batch.setdefault(l.batch_id, []).append(
            OutwardLineResponse(
                id=l.id,
                serial_text=l.serial_text,
                serial_number_id=l.serial_number_id,
                is_matched=l.is_matched,
                is_flagged_for_review=l.is_flagged_for_review,
                flag_reason=l.flag_reason,
                unit_type=l.unit_type,
                status_label=lbl,
                is_cancelled=l.is_cancelled,
            )
        )

    batch_summaries: list[BillBatchSummary] = []
    total_units = 0
    is_any_cancelled = False
    cancelled_at = None
    canceller_name = None
    cancel_reason = None

    for b, p_name, p_brand, p_model, _, _, b_c_name in rows:
        total_units += b.quantity
        if b.is_cancelled:
            is_any_cancelled = True
            cancelled_at = cancelled_at or b.cancelled_at
            canceller_name = canceller_name or b_c_name
            cancel_reason = cancel_reason or b.cancel_reason

        batch_summaries.append(
            BillBatchSummary(
                batch_id=b.id,
                product_id=b.product_id,
                product_name=p_name,
                brand=p_brand,
                model=p_model,
                quantity=b.quantity,
                matched_count=b.matched_count,
                unmatched_count=b.unmatched_count,
                flagged_count=b.flagged_count,
                is_cancelled=b.is_cancelled,
                lines=lines_by_batch.get(b.id, []),
            )
        )

    return BillDetailResponse(
        bill_number=first_b.bill_number or clean_b_num,
        shop_id=first_b.shop_id,
        shop_name=shop.name,
        shop_city=shop.city,
        shop_gstin=s_gstin,
        shop_address=s_addr,
        shop_state=s_state,
        shop_pincode=s_pincode,
        shop_phone=s_phone,
        shop_contact_person=s_contact,
        vehicle_number=v_num,
        transporter_name=t_name,
        delivery_note=d_note,
        destination=dest,
        transaction_date=first_b.transaction_date,
        created_at=first_b.created_at,
        dispatched_by_name=u_name,
        delivery_reference=clean_del_ref,
        remarks=first_b.remarks,
        total_units=total_units,
        total_batches=len(rows),
        is_cancelled=is_any_cancelled,
        cancelled_at=cancelled_at,
        cancelled_by_name=canceller_name,
        cancel_reason=cancel_reason,
        batches=batch_summaries,
    )


@router.post("/bills/{bill_number:path}/cancel", response_model=CancelBillResponse)
async def cancel_outward_bill(
    bill_number: str,
    req: CancelBillRequest,
    current_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CancelBillResponse:
    """
    Cancel an Outward Dispatch Bill (Admin Only):
    - Automatically returns all matched serial numbers back to 'available' inventory for that specific model.
    - If a serial was an unmatched 'new / old stock' serial (not in system), it is simply ignored from stock return.
    - Increments the model's current_stock_qty by the returned matched units.
    - Marks outward batches and lines as cancelled (immutable audit record preserved).
    - Logs SerialHistory entries and broadcasts WebSocket stock updates.
    """
    clean_b_num = bill_number.strip()
    if not clean_b_num:
        raise HTTPException(status_code=400, detail="Bill number cannot be blank.")

    # 1. Fetch all batches for this bill
    batches_res = await db.execute(
        select(OutwardBatch)
        .where(
            (func.lower(OutwardBatch.bill_number) == clean_b_num.lower())
            | (func.lower(OutwardBatch.delivery_reference) == clean_b_num.lower())
        )
        .with_for_update()
    )
    batches = batches_res.scalars().all()
    if not batches:
        raise HTTPException(status_code=404, detail=f"Bill '{bill_number}' not found.")

    active_batches = [b for b in batches if not b.is_cancelled]
    if not active_batches:
        raise HTTPException(
            status_code=400,
            detail=f"Bill '{clean_b_num}' has already been cancelled.",
        )

    batch_ids = [b.id for b in active_batches]

    # 2. Fetch all lines for these active batches only
    lines_res = await db.execute(
        select(OutwardLine)
        .where(OutwardLine.batch_id.in_(batch_ids))
        .with_for_update()
    )
    lines = lines_res.scalars().all()

    # 3. Fetch SerialNumber records for all lines (by serial_number_id AND serial_text)
    matched_lines = [l for l in lines if l.serial_number_id is not None]
    unmatched_lines = [l for l in lines if l.serial_number_id is None]
    all_raw_texts = [l.serial_text.strip().upper() for l in lines]

    sn_ids = [l.serial_number_id for l in matched_lines]
    sns_map: dict[uuid.UUID, SerialNumber] = {}
    if sn_ids:
        sns_res = await db.execute(
            select(SerialNumber).where(SerialNumber.id.in_(sn_ids)).with_for_update()
        )
        sns_map = {sn.id: sn for sn in sns_res.scalars().all()}

    sn_by_text: dict[str, SerialNumber] = {}
    if all_raw_texts:
        sn_text_res = await db.execute(
            select(SerialNumber).where(func.upper(SerialNumber.serial_number).in_(all_raw_texts)).with_for_update()
        )
        for sn_obj in sn_text_res.scalars().all():
            sn_by_text[sn_obj.serial_number.upper()] = sn_obj

    now = datetime.now(timezone.utc)
    cancel_note = req.reason.strip() if req.reason else "Bill cancelled by admin"

    returned_serials = []
    ignored_serials = []  # Recorded only / unmatched serials unblocked for rebilling

    for l in lines:
        l.is_cancelled = True
        sn = sns_map.get(l.serial_number_id) if l.serial_number_id else sn_by_text.get(l.serial_text.strip().upper())

        if sn:
            old_status = sn.status
            if sn.status == SerialStatus.dispatched:
                sn.status = SerialStatus.available
                sn.last_shop_id = None

            if l.is_matched:
                returned_serials.append(l.serial_text)
            else:
                ignored_serials.append(l.serial_text)

            history = SerialHistory(
                serial_number_id=sn.id,
                serial_text=l.serial_text,
                action=HistoryAction.returned,
                from_status=old_status,
                to_status=sn.status,
                shop_id=l.shop_id,
                outward_batch_id=l.batch_id,
                is_matched=l.is_matched,
                user_id=current_user.id,
                remarks=f"Bill '{clean_b_num}' cancelled by admin {current_user.full_name}: {cancel_note}. Dispatched status removed; serial unblocked for rebilling.",
            )
            db.add(history)
        else:
            # Recorded serial without inward record:
            # Cancel the outward line and record history clearing the dispatched status so it can be billed in another bill
            ignored_serials.append(l.serial_text)
            history = SerialHistory(
                serial_number_id=None,
                serial_text=l.serial_text,
                action=HistoryAction.returned,
                from_status=SerialStatus.dispatched,
                to_status=None,
                shop_id=l.shop_id,
                outward_batch_id=l.batch_id,
                is_matched=False,
                user_id=current_user.id,
                remarks=f"Bill '{clean_b_num}' cancelled by admin {current_user.full_name}: {cancel_note}. Dispatched status removed; serial unblocked for rebilling.",
            )
            db.add(history)

    # 5. Restore stock quantity on specific product models
    restored_models = []
    for b in active_batches:
        prod = await db.get(Product, b.product_id)
        if prod:
            cat = await db.get(Category, prod.category_id) if prod.category_id else None
            is_dual = cat and cat.has_dual_serial
            # Only matched units originally decremented product.current_stock_qty
            units_to_restore = (b.matched_count // 2) if is_dual else b.matched_count
            prod.current_stock_qty += units_to_restore

            restored_models.append({
                "product_id": str(prod.id),
                "model": prod.model,
                "brand": prod.brand,
                "restored_units": units_to_restore,
                "new_stock_qty": prod.current_stock_qty,
            })

        b.is_cancelled = True
        b.cancelled_at = now
        b.cancelled_by_user_id = current_user.id
        b.cancel_reason = cancel_note

    # 6. Audit log
    audit = AuditLog(
        user_id=current_user.id,
        action="BILL_CANCELLED",
        entity_type="bill",
        entity_id=clean_b_num,
        details={
            "bill_number": clean_b_num,
            "reason": cancel_note,
            "total_batches_cancelled": len(active_batches),
            "matched_serials_returned": len(returned_serials),
            "unmatched_serials_ignored": len(ignored_serials),
            "restored_models": restored_models,
        },
    )
    db.add(audit)

    # 7. Atomic DB commit
    await db.commit()

    # 8. Real-time WebSocket notification to all clients
    await ws_manager.broadcast("stock_updated", {
        "type": "bill_cancelled",
        "bill_number": clean_b_num,
        "restored_models": restored_models,
        "matched_count": len(returned_serials),
        "unmatched_count": len(ignored_serials),
    })

    return CancelBillResponse(
        success=True,
        bill_number=clean_b_num,
        message=f"Bill '{clean_b_num}' cancelled successfully. {len(returned_serials)} matched serial(s) returned to stock; {len(ignored_serials)} recorded serial(s) unblocked for rebilling.",
        cancelled_at=now,
        cancelled_by_name=current_user.full_name,
        returned_serials_count=len(returned_serials),
        ignored_serials_count=len(ignored_serials),
        returned_serials=returned_serials,
        ignored_serials=ignored_serials,
        restored_models=restored_models,
    )


@router.patch("/bills/{bill_number:path}", response_model=UpdateBillResponse)
async def update_outward_bill(
    bill_number: str,
    req: UpdateBillRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UpdateBillResponse:
    """
    Admin only: Update bill metadata (vehicle number, transporter, delivery note, destination, remarks, date).
    """
    clean_b_num = bill_number.strip()
    if not clean_b_num:
        raise HTTPException(status_code=400, detail="Bill number cannot be blank.")

    batches_res = await db.execute(
        select(OutwardBatch)
        .where(
            (func.lower(OutwardBatch.bill_number) == clean_b_num.lower())
            | (func.lower(OutwardBatch.delivery_reference) == clean_b_num.lower())
        )
        .with_for_update()
    )
    batches = batches_res.scalars().all()
    if not batches:
        raise HTTPException(status_code=404, detail=f"Bill '{bill_number}' not found.")

    for b in batches:
        if req.vehicle_number is not None:
            b.delivery_reference = req.vehicle_number.strip() or None
        if req.remarks is not None:
            b.remarks = req.remarks.strip() or None
        if req.transaction_date is not None:
            b.transaction_date = req.transaction_date

    # Also update corresponding local TallySalesVoucher if exists in local database
    tally_v_res = await db.execute(
        select(TallySalesVoucher)
        .where(func.lower(TallySalesVoucher.voucher_number) == clean_b_num.lower())
        .with_for_update()
    )
    tally_v = tally_v_res.scalars().first()
    if tally_v:
        if req.vehicle_number is not None:
            tally_v.vehicle_number = req.vehicle_number.strip() or None
        if req.transporter_name is not None:
            tally_v.transporter_name = req.transporter_name.strip() or None
        if req.delivery_note is not None:
            tally_v.delivery_note = req.delivery_note.strip() or None
        if req.destination is not None:
            tally_v.destination = req.destination.strip() or None
        if req.remarks is not None:
            tally_v.narration = req.remarks.strip() or None
        if req.transaction_date is not None:
            tally_v.date = req.transaction_date

    await db.commit()
    await ws_manager.broadcast("stock_updated", {"type": "bill_updated", "bill_number": clean_b_num})

    return UpdateBillResponse(
        success=True,
        bill_number=clean_b_num,
        message=f"Bill '{clean_b_num}' details updated successfully.",
        vehicle_number=req.vehicle_number if req.vehicle_number is not None else (batches[0].delivery_reference if batches else None),
        transporter_name=tally_v.transporter_name if tally_v else None,
        delivery_note=tally_v.delivery_note if tally_v else None,
        destination=tally_v.destination if tally_v else None,
        remarks=batches[0].remarks if batches else None,
        transaction_date=batches[0].transaction_date if batches else None,
    )


@router.delete("/bills/{bill_number:path}", response_model=DeleteBillResponse)
async def delete_outward_bill(
    bill_number: str,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> DeleteBillResponse:
    """
    Admin only: Permanently delete an outward dispatch bill and all its batches and lines.
    - If the bill was NOT already cancelled, automatically returns matched serials to available stock
      and restores product stock quantities first.
    - Removes all OutwardLine and OutwardBatch records for this bill.
    - Cleans up SerialHistory records associated with these batches.
    """
    clean_b_num = bill_number.strip()
    if not clean_b_num:
        raise HTTPException(status_code=400, detail="Bill number cannot be blank.")

    batches_res = await db.execute(
        select(OutwardBatch)
        .where(
            (func.lower(OutwardBatch.bill_number) == clean_b_num.lower())
            | (func.lower(OutwardBatch.delivery_reference) == clean_b_num.lower())
        )
        .with_for_update()
    )
    batches = batches_res.scalars().all()
    if not batches:
        raise HTTPException(status_code=404, detail=f"Bill '{bill_number}' not found.")

    batch_ids = [b.id for b in batches]

    lines_res = await db.execute(
        select(OutwardLine).where(OutwardLine.batch_id.in_(batch_ids)).with_for_update()
    )
    lines = lines_res.scalars().all()

    # If batches were not cancelled, restore stock for matched serials
    restored_count = 0
    restored_models = []
    for b in batches:
        if not b.is_cancelled:
            b_lines = [l for l in lines if l.batch_id == b.id]
            for l in b_lines:
                if l.serial_number_id or l.is_matched:
                    sn = None
                    if l.serial_number_id:
                        sn = await db.get(SerialNumber, l.serial_number_id, with_for_update=True)
                    if not sn:
                        sn_res = await db.execute(
                            select(SerialNumber).where(
                                SerialNumber.product_id == b.product_id,
                                func.upper(SerialNumber.serial_number) == l.serial_text.strip().upper(),
                            ).with_for_update()
                        )
                        sn = sn_res.scalars().first()
                    if sn:
                        if sn.status == SerialStatus.dispatched:
                            sn.status = SerialStatus.available
                            sn.last_shop_id = None
                            restored_count += 1

            prod = await db.get(Product, b.product_id)
            if prod:
                cat = await db.get(Category, prod.category_id) if prod.category_id else None
                is_dual = cat and cat.has_dual_serial
                units_to_restore = (b.matched_count // 2) if is_dual else b.matched_count
                prod.current_stock_qty += units_to_restore
                restored_models.append({
                    "product_id": str(prod.id),
                    "model": prod.model,
                    "brand": prod.brand,
                    "restored_units": units_to_restore,
                    "new_stock_qty": prod.current_stock_qty,
                })

    # Delete serial histories linked to these batches
    await db.execute(
        delete(SerialHistory).where(SerialHistory.outward_batch_id.in_(batch_ids))
    )

    # Delete lines
    await db.execute(
        delete(OutwardLine).where(OutwardLine.batch_id.in_(batch_ids))
    )

    # Delete batches
    await db.execute(
        delete(OutwardBatch).where(OutwardBatch.id.in_(batch_ids))
    )

    # Audit log
    audit = AuditLog(
        user_id=admin.id,
        action="BILL_DELETED",
        entity_type="bill",
        entity_id=clean_b_num,
        details={
            "bill_number": clean_b_num,
            "deleted_batches": len(batches),
            "deleted_lines": len(lines),
            "restored_serials_count": restored_count,
            "restored_models": restored_models,
        },
    )
    db.add(audit)

    await db.commit()
    await ws_manager.broadcast("stock_updated", {
        "type": "bill_deleted",
        "bill_number": clean_b_num,
        "restored_models": restored_models,
    })

    return DeleteBillResponse(
        success=True,
        bill_number=clean_b_num,
        message=f"Bill '{clean_b_num}' and all associated dispatch records permanently deleted.",
        deleted_batches_count=len(batches),
        deleted_lines_count=len(lines),
        restored_serials_count=restored_count,
    )


@router.put("/lines/{line_id}", response_model=UpdateOutwardLineResponse)
@router.patch("/lines/{line_id}", response_model=UpdateOutwardLineResponse)
async def update_outward_bill_line(
    line_id: uuid.UUID,
    req: UpdateOutwardLineRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UpdateOutwardLineResponse:
    """
    Admin only: Edit a serial number on an outward dispatch bill line.
    - If the new serial number matches an in-stock available serial for that model:
        * Reduces product stock quantity and marks the serial as dispatched to that shop.
    - If the new serial number is NOT in stock:
        * Treats it as 'Recorded only'.
    - If the previous serial on this line was matched from stock, it is returned to 'available' stock.
    - Accurately reconciles batch matched/unmatched counters, logs SerialHistory, and broadcasts stock_updated.
    """
    clean_new_serial = req.new_serial_number.strip().upper()
    if not clean_new_serial:
        raise HTTPException(status_code=400, detail="Serial number cannot be blank.")

    # 1. Fetch and lock OutwardLine
    line_res = await db.execute(
        select(OutwardLine).where(OutwardLine.id == line_id).with_for_update()
    )
    line = line_res.scalar_one_or_none()
    if not line:
        raise HTTPException(status_code=404, detail="Outward serial record not found.")

    # 2. Fetch and lock OutwardBatch
    batch_res = await db.execute(
        select(OutwardBatch).where(OutwardBatch.id == line.batch_id).with_for_update()
    )
    batch = batch_res.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Associated outward batch not found.")

    if batch.is_cancelled or line.is_cancelled:
        raise HTTPException(
            status_code=400,
            detail="Cannot edit a serial number on a cancelled bill.",
        )

    clean_old_serial = line.serial_text.strip().upper()

    # 3. Fetch Product & Category
    prod_res = await db.execute(
        select(Product).where(Product.id == batch.product_id).with_for_update()
    )
    product = prod_res.scalar_one_or_none()

    # If new serial is unchanged, return current state
    if clean_new_serial == clean_old_serial:
        lbl = "Flagged" if line.is_flagged_for_review else ("Matched" if line.is_matched else "Recorded only")
        return UpdateOutwardLineResponse(
            success=True,
            message=f"Serial '{clean_new_serial}' is unchanged.",
            line=OutwardLineResponse(
                id=line.id,
                serial_text=line.serial_text,
                serial_number_id=line.serial_number_id,
                is_matched=line.is_matched,
                is_flagged_for_review=line.is_flagged_for_review,
                flag_reason=line.flag_reason,
                unit_type=line.unit_type,
                status_label=lbl,
                is_cancelled=line.is_cancelled,
            ),
            batch_id=batch.id,
            matched_count=batch.matched_count,
            unmatched_count=batch.unmatched_count,
            flagged_count=batch.flagged_count,
            product_id=batch.product_id,
            current_stock_qty=product.current_stock_qty if product else 0,
        )

    # 4. Check if new serial is already scanned in this active batch
    dup_res = await db.execute(
        select(OutwardLine).where(
            OutwardLine.batch_id == batch.id,
            OutwardLine.id != line.id,
            func.upper(OutwardLine.serial_text) == clean_new_serial,
            OutwardLine.is_cancelled == False,
        )
    )
    if dup_res.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail=f"Serial '{clean_new_serial}' is already scanned in this bill batch.",
        )

    # 5. Check if new serial is currently dispatched to another active bill/shop
    prev_disp = await db.execute(
        select(OutwardLine, Shop.name.label("shop_name"))
        .join(Shop, OutwardLine.shop_id == Shop.id)
        .where(
            func.upper(OutwardLine.serial_text) == clean_new_serial,
            OutwardLine.id != line.id,
            OutwardLine.is_cancelled == False,
        )
        .order_by(OutwardLine.transaction_date.desc())
    )
    disp_row = prev_disp.first()
    if disp_row:
        p_line, p_shop = disp_row
        raise HTTPException(
            status_code=400,
            detail=f"Serial '{clean_new_serial}' was already dispatched to '{p_shop}' on {p_line.transaction_date}. Cannot assign a serial that is already dispatched.",
        )

    # 6. Release old serial if it was matched to an inventory record
    was_matched = line.is_matched or (line.serial_number_id is not None)
    old_sn = None
    if line.serial_number_id:
        old_sn = await db.get(SerialNumber, line.serial_number_id, with_for_update=True)
    elif was_matched:
        old_sn_res = await db.execute(
            select(SerialNumber).where(
                SerialNumber.product_id == batch.product_id,
                func.upper(func.trim(SerialNumber.serial_number)) == clean_old_serial,
            ).with_for_update()
        )
        old_sn = old_sn_res.scalars().first()
        if not old_sn:
            old_sn_res = await db.execute(
                select(SerialNumber).where(
                    func.upper(func.trim(SerialNumber.serial_number)) == clean_old_serial,
                ).with_for_update()
            )
            old_sn = old_sn_res.scalars().first()

    old_prod = product
    if was_matched and old_sn and old_sn.product_id != batch.product_id:
        old_prod = await db.get(Product, old_sn.product_id, with_for_update=True)

    if old_sn:
        old_sn.status = SerialStatus.available
        old_sn.last_shop_id = None
        hist_old = SerialHistory(
            serial_number_id=old_sn.id,
            serial_text=clean_old_serial,
            action=HistoryAction.returned,
            from_status=SerialStatus.dispatched,
            to_status=SerialStatus.available,
            shop_id=batch.shop_id,
            outward_batch_id=batch.id,
            is_matched=True,
            user_id=admin.id,
            remarks=f"Replaced by '{clean_new_serial}' in bill '{batch.bill_number or ''}' edit by admin {admin.full_name}. Returned to warehouse stock.",
        )
        db.add(hist_old)
        await db.flush()
    elif not was_matched:
        # Remove superseded unmatched history entry for the replaced serial on this bill
        await db.execute(
            delete(SerialHistory).where(
                SerialHistory.serial_number_id.is_(None),
                SerialHistory.outward_batch_id == batch.id,
                func.upper(func.trim(SerialHistory.serial_text)) == clean_old_serial,
                SerialHistory.action == HistoryAction.dispatched_unmatched,
            )
        )

    # 7. Check if new serial matches available stock (prefer bill model, fallback across any model in warehouse)
    new_sn_res = await db.execute(
        select(SerialNumber).where(
            SerialNumber.product_id == batch.product_id,
            func.upper(func.trim(SerialNumber.serial_number)) == clean_new_serial,
            SerialNumber.status == SerialStatus.available,
        ).with_for_update()
    )
    new_sn = new_sn_res.scalars().first()
    if not new_sn:
        new_sn_res = await db.execute(
            select(SerialNumber).where(
                func.upper(func.trim(SerialNumber.serial_number)) == clean_new_serial,
                SerialNumber.status == SerialStatus.available,
            ).with_for_update()
        )
        new_sn = new_sn_res.scalars().first()

    if not new_sn:
        dispatched_res = await db.execute(
            select(SerialNumber).where(
                func.upper(func.trim(SerialNumber.serial_number)) == clean_new_serial,
                SerialNumber.status == SerialStatus.dispatched,
            )
        )
        already_dispatched = dispatched_res.scalars().first()
        if already_dispatched:
            raise HTTPException(
                status_code=400,
                detail=f"Serial '{clean_new_serial}' is already dispatched and cannot be assigned to this bill.",
            )

    new_prod = None
    if new_sn:
        if new_sn.product_id == batch.product_id:
            new_prod = product
        elif old_prod and new_sn.product_id == old_prod.id:
            new_prod = old_prod
        else:
            new_prod = await db.get(Product, new_sn.product_id, with_for_update=True)

    is_now_matched = new_sn is not None

    if is_now_matched:
        # Match found in stock!
        new_sn.status = SerialStatus.dispatched
        new_sn.last_shop_id = batch.shop_id

        line.serial_text = clean_new_serial
        line.serial_number_id = new_sn.id
        line.is_matched = True
        line.is_flagged_for_review = False
        line.flag_reason = None
        if new_sn.unit_type:
            line.unit_type = new_sn.unit_type

        hist_new = SerialHistory(
            serial_number_id=new_sn.id,
            serial_text=clean_new_serial,
            action=HistoryAction.dispatched_matched,
            from_status=SerialStatus.available,
            to_status=SerialStatus.dispatched,
            shop_id=batch.shop_id,
            outward_batch_id=batch.id,
            is_matched=True,
            user_id=admin.id,
            remarks=f"Assigned to bill '{batch.bill_number or ''}' during edit by admin {admin.full_name}. Matched to available inward stock.",
        )
        db.add(hist_new)

        # Stock count adjustment:
        if not was_matched:
            batch.matched_count += 1
            batch.unmatched_count = max(0, batch.unmatched_count - 1)
            if new_prod:
                new_prod.current_stock_qty = max(0, new_prod.current_stock_qty - 1)
        elif old_prod and new_prod and old_prod.id != new_prod.id:
            # Cross-model swap: old returned to old_prod (+1), new dispatched from new_prod (-1)
            old_prod.current_stock_qty += 1
            new_prod.current_stock_qty = max(0, new_prod.current_stock_qty - 1)
    else:
        # Not in available stock -> Recorded only
        line.serial_text = clean_new_serial
        line.serial_number_id = None
        line.is_matched = False
        line.is_flagged_for_review = False
        line.flag_reason = None

        hist_rec = SerialHistory(
            serial_number_id=None,
            serial_text=clean_new_serial,
            action=HistoryAction.dispatched_unmatched,
            from_status=None,
            to_status=SerialStatus.dispatched,
            shop_id=batch.shop_id,
            outward_batch_id=batch.id,
            is_matched=False,
            user_id=admin.id,
            remarks=f"Recorded outward serial assigned to bill '{batch.bill_number or ''}' during edit by admin {admin.full_name} (not found in active stock).",
        )
        db.add(hist_rec)

        # Stock count adjustment:
        # If previous was matched and new is NOT matched -> old returned to stock (+1 stock)
        if was_matched:
            batch.matched_count = max(0, batch.matched_count - 1)
            batch.unmatched_count += 1
            if old_prod:
                old_prod.current_stock_qty += 1
        # If previous was NOT matched and new is NOT matched -> net stock delta is 0

    # 8. Audit Log
    audit = AuditLog(
        user_id=admin.id,
        action="BILL_SERIAL_EDITED",
        entity_type="outward_line",
        entity_id=str(line.id),
        details={
            "bill_number": batch.bill_number,
            "batch_id": str(batch.id),
            "line_id": str(line.id),
            "product_id": str(batch.product_id),
            "old_serial": clean_old_serial,
            "new_serial": clean_new_serial,
            "was_matched": was_matched,
            "is_now_matched": is_now_matched,
            "current_stock_qty": product.current_stock_qty if product else 0,
        },
    )
    db.add(audit)

    await db.commit()
    await db.refresh(line)
    await db.refresh(batch)
    if product:
        await db.refresh(product)
    if old_prod and (not product or old_prod.id != product.id):
        await db.refresh(old_prod)
    if new_prod and (not product or new_prod.id != product.id) and (not old_prod or new_prod.id != old_prod.id):
        await db.refresh(new_prod)

    # 9. Real-time broadcast
    await ws_manager.broadcast("stock_updated", {
        "type": "bill_serial_edited",
        "bill_number": batch.bill_number,
        "line_id": str(line.id),
        "product_id": str(batch.product_id),
        "old_serial": clean_old_serial,
        "new_serial": clean_new_serial,
        "is_matched": is_now_matched,
        "new_stock_qty": product.current_stock_qty if product else 0,
    })
    for extra_prod in (old_prod, new_prod):
        if extra_prod and extra_prod.id != batch.product_id:
            await ws_manager.broadcast("stock_updated", {
                "type": "bill_serial_edited",
                "bill_number": batch.bill_number,
                "line_id": str(line.id),
                "product_id": str(extra_prod.id),
                "old_serial": clean_old_serial,
                "new_serial": clean_new_serial,
                "is_matched": is_now_matched,
                "new_stock_qty": extra_prod.current_stock_qty,
            })

    lbl = "Matched" if line.is_matched else "Recorded only"
    msg = (
        f"Serial '{clean_old_serial}' updated to '{clean_new_serial}'. "
        + ("Matched to in-stock serial number (inventory stock updated)." if is_now_matched else "Not found in warehouse stock; marked as Recorded only.")
    )

    return UpdateOutwardLineResponse(
        success=True,
        message=msg,
        line=OutwardLineResponse(
            id=line.id,
            serial_text=line.serial_text,
            serial_number_id=line.serial_number_id,
            is_matched=line.is_matched,
            is_flagged_for_review=line.is_flagged_for_review,
            flag_reason=line.flag_reason,
            unit_type=line.unit_type,
            status_label=lbl,
            is_cancelled=line.is_cancelled,
        ),
        batch_id=batch.id,
        matched_count=batch.matched_count,
        unmatched_count=batch.unmatched_count,
        flagged_count=batch.flagged_count,
        product_id=batch.product_id,
        current_stock_qty=product.current_stock_qty if product else 0,
    )


@router.delete("/lines/{line_id}", response_model=DeleteOutwardLineResponse)
async def delete_outward_bill_line(
    line_id: uuid.UUID,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> DeleteOutwardLineResponse:
    """
    Admin only: Delete a serial number line from an outward bill.
    - If the serial was MATCHED:
        * Returns it to available inventory ('status' = available, 'last_shop_id' = None).
        * Restores product stock quantity (+1 unit).
        * Records 'returned' action in SerialHistory.
    - If the serial was RECORDED ONLY (unmatched):
        * Discards the serial line and deletes all its SerialHistory records.
        * Stock count is unchanged.
    - Updates/reconciles OutwardBatch quantity, matched/unmatched counters.
    - Broadcasts stock_updated via WebSocket.
    """
    # 1. Fetch and lock OutwardLine
    line_res = await db.execute(
        select(OutwardLine).where(OutwardLine.id == line_id).with_for_update()
    )
    line = line_res.scalar_one_or_none()
    if not line:
        raise HTTPException(status_code=404, detail="Outward serial record not found.")

    # 2. Fetch and lock OutwardBatch
    batch_res = await db.execute(
        select(OutwardBatch).where(OutwardBatch.id == line.batch_id).with_for_update()
    )
    batch = batch_res.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Associated outward batch not found.")

    if batch.is_cancelled or line.is_cancelled:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete a serial number from an already cancelled bill.",
        )

    clean_serial = line.serial_text.strip().upper()
    was_matched = line.is_matched or (line.serial_number_id is not None)

    # 3. Fetch Product & Category
    prod_res = await db.execute(
        select(Product).where(Product.id == batch.product_id).with_for_update()
    )
    product = prod_res.scalar_one_or_none()

    action_taken = ""
    msg = ""

    if was_matched:
        # Match from stock: return to inward available inventory
        sn = None
        if line.serial_number_id:
            sn = await db.get(SerialNumber, line.serial_number_id, with_for_update=True)
        if not sn:
            sn_res = await db.execute(
                select(SerialNumber).where(
                    SerialNumber.product_id == batch.product_id,
                    func.upper(func.trim(SerialNumber.serial_number)) == clean_serial,
                ).with_for_update()
            )
            sn = sn_res.scalars().first()
        if not sn:
            sn_res = await db.execute(
                select(SerialNumber).where(
                    func.upper(func.trim(SerialNumber.serial_number)) == clean_serial,
                ).with_for_update()
            )
            sn = sn_res.scalars().first()

        if sn:
            sn.status = SerialStatus.available
            sn.last_shop_id = None

            hist_ret = SerialHistory(
                serial_number_id=sn.id,
                serial_text=clean_serial,
                action=HistoryAction.returned,
                from_status=SerialStatus.dispatched,
                to_status=SerialStatus.available,
                shop_id=batch.shop_id,
                outward_batch_id=batch.id,
                is_matched=True,
                user_id=admin.id,
                remarks=f"Serial '{clean_serial}' removed from bill '{batch.bill_number or ''}' by admin {admin.full_name} and returned to inward stock.",
            )
            db.add(hist_ret)

        restore_prod = product
        if sn and sn.product_id != batch.product_id:
            restore_prod = await db.get(Product, sn.product_id, with_for_update=True)
        if restore_prod:
            restore_prod.current_stock_qty += 1

        action_taken = "returned_to_inward_stock"
        msg = f"Matched serial '{clean_serial}' deleted from bill and returned to warehouse inward stock."
    else:
        # Recorded only: discard it and all its history
        await db.execute(
            delete(SerialHistory).where(
                func.upper(SerialHistory.serial_text) == clean_serial,
                (SerialHistory.outward_batch_id == batch.id) | (SerialHistory.serial_number_id.is_(None)),
            )
        )
        action_taken = "discarded_with_history"
        msg = f"Recorded serial '{clean_serial}' discarded along with all its dispatch history."

    # 4. Delete the OutwardLine
    await db.delete(line)
    await db.flush()

    # 5. Fetch remaining lines in this batch to update counts
    rem_lines_res = await db.execute(
        select(OutwardLine).where(OutwardLine.batch_id == batch.id)
    )
    rem_lines = rem_lines_res.scalars().all()

    if not rem_lines:
        batch_rem_qty = 0
        batch_id = batch.id
        await db.delete(batch)
    else:
        batch.quantity = len(rem_lines)
        batch.matched_count = sum(1 for l in rem_lines if l.is_matched)
        batch.unmatched_count = sum(1 for l in rem_lines if not l.is_matched and not l.is_flagged_for_review)
        batch.flagged_count = sum(1 for l in rem_lines if l.is_flagged_for_review)
        batch_rem_qty = batch.quantity
        batch_id = batch.id

    # 6. Audit log
    audit = AuditLog(
        user_id=admin.id,
        action="BILL_SERIAL_DELETED",
        entity_type="outward_line",
        entity_id=str(line_id),
        details={
            "bill_number": batch.bill_number,
            "batch_id": str(batch_id),
            "serial": clean_serial,
            "was_matched": was_matched,
            "action_taken": action_taken,
            "remaining_batch_qty": batch_rem_qty,
            "new_stock_qty": product.current_stock_qty if product else 0,
        },
    )
    db.add(audit)

    await db.commit()
    if product:
        await db.refresh(product)

    # 7. WebSocket notification
    await ws_manager.broadcast("stock_updated", {
        "type": "bill_serial_deleted",
        "bill_number": batch.bill_number,
        "line_id": str(line_id),
        "product_id": str(batch.product_id),
        "serial": clean_serial,
        "was_matched": was_matched,
        "action_taken": action_taken,
        "new_stock_qty": product.current_stock_qty if product else 0,
    })

    return DeleteOutwardLineResponse(
        success=True,
        message=msg,
        deleted_serial=clean_serial,
        was_matched=was_matched,
        action_taken=action_taken,
        batch_id=batch_id,
        batch_remaining_quantity=batch_rem_qty,
        product_id=batch.product_id,
        current_stock_qty=product.current_stock_qty if product else 0,
    )