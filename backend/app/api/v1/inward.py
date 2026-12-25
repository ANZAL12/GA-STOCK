from datetime import date, datetime, timezone
from typing import Annotated, Any, Optional
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import get_current_device_optional, get_current_user, require_admin
from app.core.timestamps import resolve_offline_timestamps
from app.core.websocket_manager import ws_manager
from app.database import get_db
from app.models.audit import AuditLog
from app.models.category import Category
from app.models.device import Device
from app.models.enums import HistoryAction, SerialStatus, UserRole
from app.models.history import SerialHistory
from app.models.inward import InwardBatch, InwardLine
from app.models.outward import OutwardLine
from app.models.product import Product
from app.models.serial import SerialNumber
from app.models.shop import Shop
from app.models.user import User
from app.schemas.inward import (
    InwardBatchCreate,
    InwardBatchResponse,
    InwardMultiBatchCreate,
    InwardMultiBatchResponse,
    InwardProductBatchItem,
    InwardRejectRequest,
    InwardValidateSerialRequest,
    InwardValidateSerialResponse,
    PendingInwardBatchUpdate,
)

router = APIRouter(prefix="/inward", tags=["inward"])


def _requires_admin_verification(
    current_user: User,
    device_id: Optional[uuid.UUID],
    x_device_id: Optional[str],
    x_device_uid: Optional[str],
    user_agent: Optional[str],
) -> bool:
    """
    Mobile and non-admin staff inward submissions must be verified by an Admin
    before serials enter inventory and product stock quantities increment.
    """
    if current_user.role != UserRole.admin:
        return True
    if device_id is not None:
        return True
    if (x_device_id and x_device_id.strip()) or (x_device_uid and x_device_uid.strip()):
        return True
    if user_agent and "dart" in user_agent.lower():
        return True
    return False


async def _find_pending_serial_map(
    db: AsyncSession,
    candidate_serials: Optional[set[str]] = None,
    exclude_batch_id: Optional[uuid.UUID] = None,
) -> dict[str, tuple[InwardBatch, str, str, str, Optional[str]]]:
    """Return {SERIAL_UPPER: (batch, prod_name, prod_brand, prod_model, unit_type)} for pending batches."""
    q = (
        select(
            InwardBatch,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
        )
        .join(Product, InwardBatch.product_id == Product.id)
        .where(InwardBatch.verification_status == "pending")
    )
    if exclude_batch_id is not None:
        q = q.where(InwardBatch.id != exclude_batch_id)

    res = await db.execute(q)
    upper_candidates = {s.upper() for s in candidate_serials} if candidate_serials else None
    found: dict[str, tuple[InwardBatch, str, str, str, Optional[str]]] = {}
    for batch, p_name, p_brand, p_model in res.all():
        for entry in batch.pending_serials or []:
            sn = str(entry.get("serial_number", "")).strip()
            if not sn:
                continue
            sn_up = sn.upper()
            if upper_candidates is not None and sn_up not in upper_candidates:
                continue
            if sn_up not in found:
                found[sn_up] = (batch, p_name, p_brand, p_model, entry.get("unit_type"))
    return found


def _extract_batch_serials_and_units(
    batch: InwardBatch,
    db_serials: Optional[list[tuple[str, Optional[str]]]] = None,
) -> tuple[list[str], Optional[dict[str, str]]]:
    if batch.verification_status != "verified" and batch.pending_serials:
        serials: list[str] = []
        units: dict[str, str] = {}
        for item in batch.pending_serials:
            sn = str(item.get("serial_number", "")).strip()
            if sn:
                serials.append(sn)
                if item.get("unit_type"):
                    units[sn] = str(item["unit_type"])
        return serials, (units or None)

    if db_serials is not None:
        serials = [s for s, _ in db_serials]
        units = {s: u for s, u in db_serials if u}
        return serials, (units or None)

    return [], None


def _build_inward_batch_response(
    batch: InwardBatch,
    product: Product,
    receiver_name: str,
    cat: Optional[Category] = None,
    device_label: Optional[str] = None,
    serials: Optional[list[str]] = None,
    unit_types: Optional[dict[str, str]] = None,
) -> InwardBatchResponse:
    return InwardBatchResponse(
        id=batch.id,
        product_id=product.id,
        product_name=product.name,
        brand=product.brand,
        model=product.model,
        inward_type=batch.inward_type,
        invoice_reference=batch.invoice_reference,
        transaction_date=batch.transaction_date,
        quantity=batch.quantity,
        received_by_user_id=batch.received_by_user_id,
        received_by_name=receiver_name,
        device_id=batch.device_id,
        device_label=device_label,
        remarks=batch.remarks,
        created_at=batch.created_at,
        serials=serials if serials is not None else [],
        unit_types=unit_types,
        verification_status=batch.verification_status,
        verified_by_user_id=batch.verified_by_user_id,
        verified_at=batch.verified_at,
        rejection_reason=batch.rejection_reason,
        category_id=cat.id if cat else product.category_id,
        category_name=cat.name if cat else None,
        has_dual_serial=cat.has_dual_serial if cat else None,
        product_source=product.source,
    )


async def _validate_serials_against_inventory(
    db: AsyncSession,
    product_id: uuid.UUID,
    inward_type: str,
    raw_serials: list[str],
    exclude_batch_id: Optional[uuid.UUID] = None,
) -> tuple[dict[str, tuple[Any, str, str]], dict[str, str]]:
    """Validate serial list against existing SerialNumber, OutwardLine, and pending mobile inward batches."""
    pending_map = await _find_pending_serial_map(
        db,
        candidate_serials=set(raw_serials),
        exclude_batch_id=exclude_batch_id,
    )
    for s in raw_serials:
        hit = pending_map.get(s.upper())
        if hit:
            _, p_name, p_brand, p_model, _ = hit
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Serial '{s}' is already awaiting Admin verification under '{p_brand} {p_name} ({p_model})'.",
            )

    existing_res = await db.execute(
        select(SerialNumber, Product.name.label("product_name"), Product.model.label("product_model"))
        .join(Product, SerialNumber.product_id == Product.id)
        .where(SerialNumber.serial_number.in_(raw_serials))
    )
    existing_rows = {row[0].serial_number: row for row in existing_res.all()}

    existing_outward_res = await db.execute(
        select(OutwardLine.serial_text, Shop.name.label("shop_name"))
        .join(Shop, OutwardLine.shop_id == Shop.id)
        .where(
            OutwardLine.serial_text.in_(raw_serials),
            OutwardLine.is_cancelled == False,
        )
    )
    already_disp_lines = {row[0]: row[1] for row in existing_outward_res.all()}

    if inward_type == "stock_in":
        for s in raw_serials:
            if s in existing_rows:
                sn, pname, pmodel = existing_rows[s]
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Serial '{s}' is already registered under '{pname} ({pmodel})'. For returns, select 'Returned Product'.",
                )
            if s in already_disp_lines:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Serial '{s}' was previously dispatched to '{already_disp_lines[s]}'. For returns, select 'Returned Product'.",
                )
    elif inward_type == "return":
        for s in raw_serials:
            if s in existing_rows:
                sn, pname, pmodel = existing_rows[s]
                if sn.product_id != product_id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Cannot return serial '{s}' under this model: it belongs to '{pname} ({pmodel})'.",
                    )
    elif inward_type == "damaged":
        for s in raw_serials:
            if s in existing_rows:
                sn, pname, pmodel = existing_rows[s]
                if sn.product_id != product_id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Cannot record damaged serial '{s}' under this model: it belongs to '{pname} ({pmodel})'.",
                    )
                if sn.status == SerialStatus.damaged:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Serial '{s}' is already registered as Damaged.",
                    )

    return existing_rows, already_disp_lines


async def _apply_batch_stock_and_lines(
    db: AsyncSession,
    batch: InwardBatch,
    product: Product,
    cat: Optional[Category],
    inward_type: str,
    raw_serials: list[str],
    unit_types: Optional[dict[str, str]],
    existing_rows: dict[str, tuple[Any, str, str]],
    acting_user_id: uuid.UUID,
    device_id: Optional[uuid.UUID],
    remarks: Optional[str],
    ts_kwargs: dict[str, Any],
    resolved_ts: Optional[datetime] = None,
) -> list[str]:
    """Commit SerialNumber, InwardLine, SerialHistory and update Product stock for a verified inward batch."""
    created_serials: list[str] = []
    for sn_text in raw_serials:
        u_type = unit_types.get(sn_text) if unit_types else None
        target_status = SerialStatus.damaged if inward_type == "damaged" else SerialStatus.available
        hist_action = (
            HistoryAction.status_changed if inward_type == "damaged"
            else HistoryAction.returned if inward_type == "return"
            else HistoryAction.inward_recorded
        )

        if sn_text in existing_rows:
            sn_record, _, _ = existing_rows[sn_text]
            from_st = sn_record.status
            sn_record.status = target_status
            if inward_type == "return":
                sn_record.last_shop_id = None
            if u_type:
                sn_record.unit_type = u_type
            if resolved_ts:
                sn_record.updated_at = resolved_ts
        else:
            from_st = None
            sn_record = SerialNumber(
                serial_number=sn_text,
                product_id=product.id,
                status=target_status,
                last_shop_id=None,
                unit_type=u_type,
                **ts_kwargs,
            )
            db.add(sn_record)
            await db.flush()

        line = InwardLine(
            batch_id=batch.id,
            serial_number_id=sn_record.id,
            **ts_kwargs,
        )
        db.add(line)

        history = SerialHistory(
            serial_number_id=sn_record.id,
            serial_text=sn_text,
            action=hist_action,
            from_status=from_st,
            to_status=target_status,
            inward_batch_id=batch.id,
            user_id=acting_user_id,
            device_id=device_id,
            remarks=f"Inward [{inward_type}]: {remarks or ''}".strip(),
            **ts_kwargs,
        )
        db.add(history)
        created_serials.append(sn_text)

    inward_units_count = (len(raw_serials) // 2) if (cat and cat.has_dual_serial) else len(raw_serials)
    if inward_type in ("stock_in", "return"):
        product.current_stock_qty += inward_units_count

    product.has_had_inward = True
    return created_serials


@router.post("/validate-serial", response_model=InwardValidateSerialResponse)
async def validate_serial(
    req: InwardValidateSerialRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    product_id: Optional[uuid.UUID] = None,
) -> InwardValidateSerialResponse:
    """
    Real-time check for barcode scanner on mobile:
    Verifies if a serial number is valid for the chosen inward type:
    - stock_in: New direct from company (must not exist)
    - return: Returned product (can be previously dispatched, restores to available)
    - damaged: Damaged product (marked as damaged, does not increase saleable stock)
    """
    clean_serial = req.serial_number.strip()
    inward_type = (req.inward_type or "stock_in").lower()

    if not clean_serial:
        return InwardValidateSerialResponse(
            serial_number="",
            is_valid=False,
            already_exists=False,
            message="Serial number cannot be blank.",
        )

    target_product_id = req.product_id or product_id

    # Block serials already sitting inside a pending mobile inward batch
    pending_hit = (
        await _find_pending_serial_map(db, candidate_serials={clean_serial, clean_serial.upper()})
    ).get(clean_serial.upper())
    if pending_hit:
        _, p_name, p_brand, p_model, p_utype = pending_hit
        model_display = f"{p_brand} {p_name} ({p_model})"
        return InwardValidateSerialResponse(
            serial_number=clean_serial,
            is_valid=False,
            already_exists=True,
            registered_model_name=model_display,
            brand=p_brand,
            model=p_model,
            unit_type=p_utype,
            message=f"Serial '{clean_serial}' is already in a pending mobile inward awaiting Admin verification ({model_display}).",
        )

    # Check database for existing serial (indexed seek with limit 1)
    query = (
        select(
            SerialNumber,
            Product.name.label("product_name"),
            Product.model.label("product_model"),
            Product.brand.label("product_brand"),
            Category.has_dual_serial.label("has_dual_serial"),
        )
        .join(Product, SerialNumber.product_id == Product.id)
        .join(Category, Product.category_id == Category.id)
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

    # Query OutwardLine ONLY if not found in SerialNumber (out_row is only used when row is None)
    out_row = None
    if not row:
        out_res = await db.execute(
            select(
                OutwardLine,
                Shop.name.label("shop_name"),
                Product.name.label("product_name"),
                Product.model.label("product_model"),
                Product.brand.label("product_brand"),
                Category.has_dual_serial.label("has_dual_serial"),
            )
            .join(Shop, OutwardLine.shop_id == Shop.id)
            .outerjoin(Product, OutwardLine.product_id == Product.id)
            .outerjoin(Category, Product.category_id == Category.id)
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
        out_row = out_res.first()

    if inward_type == "return":
        # Case 2: Returned product
        if row:
            sn, prod_name, prod_model, prod_brand, has_dual = row
            model_display = f"{prod_brand} {prod_name} ({prod_model})"
            if target_product_id and sn.product_id != target_product_id:
                return InwardValidateSerialResponse(
                    serial_number=clean_serial,
                    is_valid=False,
                    already_exists=True,
                    registered_model_name=model_display,
                    registered_model_id=sn.product_id,
                    brand=prod_brand,
                    model=prod_model,
                    unit_type=sn.unit_type,
                    has_dual_serial=has_dual,
                    message=f"Serial '{clean_serial}' belongs to {model_display}, not the selected model.",
                )
            if sn.status == SerialStatus.dispatched:
                return InwardValidateSerialResponse(
                    serial_number=clean_serial,
                    is_valid=True,
                    already_exists=True,
                    requires_confirmation=False,
                    warning_not_dispatched=False,
                    registered_model_name=model_display,
                    registered_model_id=sn.product_id,
                    brand=prod_brand,
                    model=prod_model,
                    unit_type=sn.unit_type,
                    has_dual_serial=has_dual,
                    message=f"Returned unit verified ({model_display}). Will restore to Available stock.",
                )
            else:
                # Tracked in system, but previously not in dispatched status (e.g. 'available' or 'damaged')
                st_label = "Available in godown stock" if sn.status == SerialStatus.available else sn.status.value
                return InwardValidateSerialResponse(
                    serial_number=clean_serial,
                    is_valid=True,
                    already_exists=True,
                    requires_confirmation=True,
                    warning_not_dispatched=True,
                    registered_model_name=model_display,
                    registered_model_id=sn.product_id,
                    brand=prod_brand,
                    model=prod_model,
                    unit_type=sn.unit_type,
                    has_dual_serial=has_dual,
                    message=f"Serial '{clean_serial}' was previously dispatched (currently {st_label}). Confirm to process as return anyway?",
                )
        elif out_row:
            out_line, shop_name, prod_name, prod_model, prod_brand, has_dual = out_row
            model_display = f"{prod_brand} {prod_name} ({prod_model})" if prod_name else "Unknown"
            if target_product_id and out_line.product_id != target_product_id:
                return InwardValidateSerialResponse(
                    serial_number=clean_serial,
                    is_valid=False,
                    already_exists=True,
                    registered_model_name=model_display,
                    registered_model_id=out_line.product_id,
                    brand=prod_brand,
                    model=prod_model,
                    unit_type=out_line.unit_type,
                    has_dual_serial=has_dual,
                    message=f"Serial '{clean_serial}' belongs to {model_display}, not the selected model.",
                )
            return InwardValidateSerialResponse(
                serial_number=clean_serial,
                is_valid=True,
                already_exists=True,
                requires_confirmation=False,
                warning_not_dispatched=False,
                registered_model_name=model_display,
                registered_model_id=out_line.product_id,
                brand=prod_brand,
                model=prod_model,
                unit_type=out_line.unit_type,
                has_dual_serial=has_dual,
                message=f"Returned unit (previously dispatched to {shop_name}). Will restore to Available stock.",
            )
        else:
            return InwardValidateSerialResponse(
                serial_number=clean_serial,
                is_valid=True,
                already_exists=False,
                requires_confirmation=False,
                warning_not_dispatched=True,
                registered_model_name=None,
                registered_model_id=None,
                message=f"Serial '{clean_serial}' has no previous dispatch record in the system.",
            )

    elif inward_type == "damaged":
        # Case 3: Damaged product
        if row:
            sn, prod_name, prod_model, prod_brand, has_dual = row
            model_display = f"{prod_brand} {prod_name} ({prod_model})"
            if target_product_id and sn.product_id != target_product_id:
                return InwardValidateSerialResponse(
                    serial_number=clean_serial,
                    is_valid=False,
                    already_exists=True,
                    registered_model_name=model_display,
                    registered_model_id=sn.product_id,
                    brand=prod_brand,
                    model=prod_model,
                    unit_type=sn.unit_type,
                    has_dual_serial=has_dual,
                    message=f"Serial '{clean_serial}' belongs to {model_display}, not the selected model.",
                )
            if sn.status == SerialStatus.damaged:
                return InwardValidateSerialResponse(
                    serial_number=clean_serial,
                    is_valid=False,
                    already_exists=True,
                    registered_model_name=model_display,
                    registered_model_id=sn.product_id,
                    brand=prod_brand,
                    model=prod_model,
                    unit_type=sn.unit_type,
                    has_dual_serial=has_dual,
                    message=f"Serial '{clean_serial}' is already registered as Damaged.",
                )
            return InwardValidateSerialResponse(
                serial_number=clean_serial,
                is_valid=True,
                already_exists=True,
                registered_model_name=model_display,
                registered_model_id=sn.product_id,
                brand=prod_brand,
                model=prod_model,
                unit_type=sn.unit_type,
                has_dual_serial=has_dual,
                message=f"Unit will be inwarded as Damaged (does not increase saleable stock).",
            )
        elif out_row:
            out_line, shop_name, prod_name, prod_model, prod_brand, has_dual = out_row
            model_display = f"{prod_brand} {prod_name} ({prod_model})" if prod_name else "Unknown"
            if target_product_id and out_line.product_id != target_product_id:
                return InwardValidateSerialResponse(
                    serial_number=clean_serial,
                    is_valid=False,
                    already_exists=True,
                    registered_model_name=model_display,
                    registered_model_id=out_line.product_id,
                    brand=prod_brand,
                    model=prod_model,
                    unit_type=out_line.unit_type,
                    has_dual_serial=has_dual,
                    message=f"Serial '{clean_serial}' belongs to {model_display}, not the selected model.",
                )
            return InwardValidateSerialResponse(
                serial_number=clean_serial,
                is_valid=True,
                already_exists=True,
                registered_model_name=model_display,
                registered_model_id=out_line.product_id,
                brand=prod_brand,
                model=prod_model,
                unit_type=out_line.unit_type,
                has_dual_serial=has_dual,
                message=f"Previously dispatched unit (shop {shop_name}) will be inwarded as Damaged.",
            )
        else:
            return InwardValidateSerialResponse(
                serial_number=clean_serial,
                is_valid=True,
                already_exists=False,
                registered_model_name=None,
                registered_model_id=None,
                message="New unit will be recorded as Damaged (does not increase saleable stock).",
            )

    else:
        # Case 1: Standard Stock In (Direct from Company)
        if row:
            sn, prod_name, prod_model, prod_brand, has_dual = row
            model_display = f"{prod_brand} {prod_name} ({prod_model})"
            if sn.status == SerialStatus.dispatched:
                return InwardValidateSerialResponse(
                    serial_number=clean_serial,
                    is_valid=False,
                    already_exists=True,
                    registered_model_name=model_display,
                    registered_model_id=sn.product_id,
                    brand=prod_brand,
                    model=prod_model,
                    unit_type=sn.unit_type,
                    has_dual_serial=has_dual,
                    message=f"Serial '{clean_serial}' was previously dispatched. If receiving back, select 'Returned Product' mode.",
                )
            return InwardValidateSerialResponse(
                serial_number=clean_serial,
                is_valid=False,
                already_exists=True,
                registered_model_name=model_display,
                registered_model_id=sn.product_id,
                brand=prod_brand,
                model=prod_model,
                unit_type=sn.unit_type,
                has_dual_serial=has_dual,
                message=f"Serial '{clean_serial}' is already registered under {model_display}.",
            )

        if out_row:
            out_line, shop_name, prod_name, prod_model, prod_brand, has_dual = out_row
            model_display = f"{prod_brand} {prod_name} ({prod_model})" if prod_name else "Unknown"
            return InwardValidateSerialResponse(
                serial_number=clean_serial,
                is_valid=False,
                already_exists=True,
                registered_model_name=model_display,
                registered_model_id=out_line.product_id,
                brand=prod_brand,
                model=prod_model,
                unit_type=out_line.unit_type,
                has_dual_serial=has_dual,
                message=f"Serial '{clean_serial}' was previously dispatched to shop '{shop_name}'. If receiving back, select 'Returned Product' mode.",
            )

        return InwardValidateSerialResponse(
            serial_number=clean_serial,
            is_valid=True,
            already_exists=False,
            message="Serial is available for company stock in.",
        )


@router.get("/validate-serial", response_model=InwardValidateSerialResponse)
async def validate_serial_get(
    serial_number: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    product_id: Optional[uuid.UUID] = None,
    inward_type: Optional[str] = "stock_in",
) -> InwardValidateSerialResponse:
    req = InwardValidateSerialRequest(serial_number=serial_number, inward_type=inward_type, product_id=product_id)
    return await validate_serial(req=req, current_user=current_user, db=db, product_id=product_id)


@router.post("/batch", response_model=InwardBatchResponse, status_code=status.HTTP_201_CREATED)
@router.post("/batches", response_model=InwardBatchResponse, status_code=status.HTTP_201_CREATED)
async def create_inward_batch(
    req: InwardBatchCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    x_device_id: Annotated[Optional[str], Header(alias="X-Device-Id")] = None,
    x_device_uid: Annotated[Optional[str], Header(alias="X-Device-Uid")] = None,
    user_agent: Annotated[Optional[str], Header(alias="User-Agent")] = None,
) -> InwardBatchResponse:
    """
    Record an inward stock batch inside a single atomic transaction.
    Record an inward stock batch inside a single atomic transaction.
    Supports three inward types:
    1) 'stock_in': Direct from company (new serials, +stock, status: Available)
    2) 'return': Returned product (frees previously dispatched serials, +stock, status: Available)
    3) 'damaged': Damaged product (status: Damaged, stock unaffected)
    """
    inward_type = (req.inward_type or "stock_in").lower()
    if inward_type not in ("stock_in", "return", "damaged"):
        inward_type = "stock_in"

    # 0. Idempotency check: if client_request_id was already committed, return existing batch
    if req.client_request_id:
        existing_log_res = await db.execute(
            select(AuditLog)
            .where(AuditLog.action.in_(["INWARD_SUBMITTED", "INWARD_MULTI_BATCH"]))
            .order_by(AuditLog.created_at.desc())
            .limit(100)
        )
        for log in existing_log_res.scalars().all():
            if log.details and log.details.get("client_request_id") == req.client_request_id:
                batch_id_str = log.details.get("batch_id") or (log.details.get("batch_ids") and log.details["batch_ids"][0])
                if batch_id_str:
                    b_uuid = uuid.UUID(batch_id_str)
                    existing_b = await db.execute(
                        select(
                            InwardBatch,
                            Product.name.label("product_name"),
                            Product.brand.label("product_brand"),
                            Product.model.label("product_model"),
                            User.full_name.label("receiver_name"),
                        )
                        .join(Product, InwardBatch.product_id == Product.id)
                        .join(User, InwardBatch.received_by_user_id == User.id)
                        .where(InwardBatch.id == b_uuid)
                    )
                    cached_b = existing_b.first()
                    if cached_b:
                        b_obj, p_name, p_brand, p_model, u_name = cached_b
                        cached_lines = await db.execute(
                            select(SerialNumber.serial_number, SerialNumber.unit_type)
                            .join(InwardLine, InwardLine.serial_number_id == SerialNumber.id)
                            .where(InwardLine.batch_id == b_obj.id)
                        )
                        sn_list, u_map = _extract_batch_serials_and_units(b_obj, cached_lines.all())
                        return InwardBatchResponse(
                            id=b_obj.id,
                            product_id=b_obj.product_id,
                            product_name=p_name,
                            brand=p_brand,
                            model=p_model,
                            inward_type=b_obj.inward_type,
                            invoice_reference=b_obj.invoice_reference,
                            transaction_date=b_obj.transaction_date,
                            quantity=b_obj.quantity,
                            received_by_user_id=b_obj.received_by_user_id,
                            received_by_name=u_name,
                            device_id=b_obj.device_id,
                            remarks=b_obj.remarks,
                            created_at=b_obj.created_at,
                            serials=sn_list,
                            unit_types=u_map,
                            verification_status=b_obj.verification_status,
                        )

    # 1. Clean serial numbers
    raw_serials = [s.strip() for s in req.serials if s.strip()]
    if not raw_serials:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one serial number is required.",
        )

    # 2. Check for duplicate serials within the batch itself
    seen = set()
    for s in raw_serials:
        if s in seen:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Duplicate serial number in this batch: '{s}'. Each serial must be unique.",
            )
        seen.add(s)

    # 3. Check device if header is present
    device = await get_current_device_optional(x_device_id=x_device_id, x_device_uid=x_device_uid, db=db)
    device_id = device.id if device else None
    is_mobile_submission = _requires_admin_verification(
        current_user=current_user,
        device_id=device_id,
        x_device_id=x_device_id,
        x_device_uid=x_device_uid,
        user_agent=user_agent,
    )

    # 4. Lock product row for atomic stock update
    prod_res = await db.execute(
        select(Product).where(Product.id == req.product_id).with_for_update()
    )
    product = prod_res.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")
    if not product.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Product is deactivated.")

    # 4b. If category has dual serials, ensure equal numbers of indoor and outdoor units
    cat_res = await db.execute(select(Category).where(Category.id == product.category_id))
    cat = cat_res.scalar_one_or_none()
    if cat and cat.has_dual_serial:
        indoor_count = sum(1 for s in raw_serials if (req.unit_types or {}).get(s) == "indoor")
        outdoor_count = sum(1 for s in raw_serials if (req.unit_types or {}).get(s) == "outdoor")
        if indoor_count != outdoor_count:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Indoor and Outdoor unit counts must match for dual-serial model '{product.name}'. "
                    f"Scanned: {indoor_count} Indoor unit(s), {outdoor_count} Outdoor unit(s). "
                    "Equal numbers of indoor and outdoor units are required to store."
                ),
            )

    # 5. Validate against existing SerialNumber, OutwardLine, and pending mobile inward batches
    existing_rows, _ = await _validate_serials_against_inventory(
        db=db,
        product_id=product.id,
        inward_type=inward_type,
        raw_serials=raw_serials,
    )

    resolved_ts, effective_tx_date = resolve_offline_timestamps(
        req.created_at, req.transaction_date, req.model_fields_set
    )
    ts_kwargs = {"created_at": resolved_ts} if resolved_ts else {}

    pending_payload = (
        [
            {
                "serial_number": s,
                "unit_type": (req.unit_types or {}).get(s),
            }
            for s in raw_serials
        ]
        if is_mobile_submission
        else None
    )

    # 6. Create InwardBatch
    batch = InwardBatch(
        product_id=product.id,
        inward_type=inward_type,
        invoice_reference=req.invoice_reference.strip() if req.invoice_reference else None,
        transaction_date=effective_tx_date,
        received_by_user_id=current_user.id,
        device_id=device_id,
        quantity=len(raw_serials),
        remarks=req.remarks.strip() if req.remarks else None,
        verification_status="pending" if is_mobile_submission else "verified",
        pending_serials=pending_payload,
        **ts_kwargs,
    )
    db.add(batch)
    await db.flush()

    if is_mobile_submission:
        created_serials = list(raw_serials)
        audit = AuditLog(
            user_id=current_user.id,
            device_id=device_id,
            action="INWARD_PENDING_CREATED",
            entity_type="inward_batch",
            entity_id=str(batch.id),
            details={
                "batch_id": str(batch.id),
                "client_request_id": req.client_request_id,
                "product_id": str(product.id),
                "product_name": product.name,
                "inward_type": inward_type,
                "quantity": len(raw_serials),
                "invoice_reference": batch.invoice_reference,
                "serials_sample": raw_serials[:5],
            },
            **ts_kwargs,
        )
        db.add(audit)
        await db.commit()
        await db.refresh(batch)

        resp = _build_inward_batch_response(
            batch=batch,
            product=product,
            receiver_name=current_user.full_name,
            cat=cat,
            device_label=device.label if device else None,
            serials=created_serials,
            unit_types=req.unit_types,
        )

        await ws_manager.broadcast("inward_pending", {
            "type": "inward_pending",
            "batch_id": str(batch.id),
            "product_id": str(product.id),
            "quantity": len(raw_serials),
        })
        return resp

    # 7 & 8. Direct verified submission (non-mobile): create SerialNumber, InwardLine, SerialHistory & update stock
    created_serials = await _apply_batch_stock_and_lines(
        db=db,
        batch=batch,
        product=product,
        cat=cat,
        inward_type=inward_type,
        raw_serials=raw_serials,
        unit_types=req.unit_types,
        existing_rows=existing_rows,
        acting_user_id=current_user.id,
        device_id=device_id,
        remarks=req.remarks,
        ts_kwargs=ts_kwargs,
        resolved_ts=resolved_ts,
    )

    # 9. Audit log
    audit = AuditLog(
        user_id=current_user.id,
        device_id=device_id,
        action="INWARD_SUBMITTED",
        entity_type="inward_batch",
        entity_id=str(batch.id),
        details={
            "batch_id": str(batch.id),
            "client_request_id": req.client_request_id,
            "product_id": str(product.id),
            "product_name": product.name,
            "inward_type": inward_type,
            "quantity": len(raw_serials),
            "invoice_reference": batch.invoice_reference,
            "serials_sample": raw_serials[:5],
        },
        **ts_kwargs,
    )
    db.add(audit)

    await db.commit()
    await db.refresh(batch)

    resp = _build_inward_batch_response(
        batch=batch,
        product=product,
        receiver_name=current_user.full_name,
        cat=cat,
        device_label=device.label if device else None,
        serials=created_serials,
        unit_types=req.unit_types,
    )

    await ws_manager.broadcast("stock_updated", {
        "type": "inward",
        "inward_type": inward_type,
        "product_id": str(product.id),
        "current_stock_qty": product.current_stock_qty,
        "quantity": len(raw_serials),
        "invoice_reference": batch.invoice_reference,
    })

    return resp


@router.post("/multi-batch", response_model=InwardMultiBatchResponse, status_code=status.HTTP_201_CREATED)
async def create_inward_multi_batch(
    req: InwardMultiBatchCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    x_device_id: Annotated[Optional[str], Header(alias="X-Device-Id")] = None,
    x_device_uid: Annotated[Optional[str], Header(alias="X-Device-Uid")] = None,
    user_agent: Annotated[Optional[str], Header(alias="User-Agent")] = None,
) -> InwardMultiBatchResponse:
    """
    Record inward stock across multiple products inside a SINGLE atomic transaction.
    - All models and serials are verified and recorded together.
    - If any validation fails or network disconnects mid-flight, nothing is committed.
    - Supports idempotency via client_request_id so retrying after network errors returns the saved result.
    """
    # 0. Idempotency check: if client_request_id was already committed, return existing batches
    if req.client_request_id:
        existing_log_res = await db.execute(
            select(AuditLog)
            .where(AuditLog.action == "INWARD_MULTI_BATCH")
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
                            InwardBatch,
                            Product.name.label("product_name"),
                            Product.brand.label("product_brand"),
                            Product.model.label("product_model"),
                            User.full_name.label("receiver_name"),
                        )
                        .join(Product, InwardBatch.product_id == Product.id)
                        .join(User, InwardBatch.received_by_user_id == User.id)
                        .where(InwardBatch.id.in_(b_uuids))
                        .order_by(InwardBatch.created_at.asc())
                    )
                    cached_rows = rows_res.all()
                    cached_batch_ids = [b.id for b, _, _, _, _ in cached_rows]
                    cached_lines_res = await db.execute(
                        select(InwardLine.batch_id, SerialNumber.serial_number, SerialNumber.unit_type)
                        .join(SerialNumber, InwardLine.serial_number_id == SerialNumber.id)
                        .where(InwardLine.batch_id.in_(cached_batch_ids))
                    )
                    serials_by_batch: dict[uuid.UUID, list[tuple[str, Optional[str]]]] = {}
                    for b_id, s_text, u_tp in cached_lines_res.all():
                        serials_by_batch.setdefault(b_id, []).append((s_text, u_tp))

                    cached_responses = []
                    tot_units = 0
                    any_pending = False
                    for b, p_name, p_brand, p_model, u_name in cached_rows:
                        tot_units += b.quantity
                        if b.verification_status == "pending":
                            any_pending = True
                        b_serials, b_units = _extract_batch_serials_and_units(b, serials_by_batch.get(b.id))
                        cached_responses.append(
                            InwardBatchResponse(
                                id=b.id,
                                product_id=b.product_id,
                                product_name=p_name,
                                brand=p_brand,
                                model=p_model,
                                inward_type=b.inward_type,
                                invoice_reference=b.invoice_reference,
                                transaction_date=b.transaction_date,
                                quantity=b.quantity,
                                received_by_user_id=b.received_by_user_id,
                                received_by_name=u_name,
                                device_id=b.device_id,
                                remarks=b.remarks,
                                created_at=b.created_at,
                                serials=b_serials,
                                unit_types=b_units,
                                verification_status=b.verification_status,
                            )
                        )
                    return InwardMultiBatchResponse(
                        batches=cached_responses,
                        total_units=tot_units,
                        invoice_reference=req.invoice_reference,
                        verification_status="pending" if any_pending else "verified",
                        pending_verification=any_pending,
                    )

    # 1. Validate items
    if not req.items:
        raise HTTPException(status_code=400, detail="At least one product item is required.")

    # 2. Check device
    device = await get_current_device_optional(x_device_id=x_device_id, x_device_uid=x_device_uid, db=db)
    device_id = device.id if device else None
    is_mobile_submission = _requires_admin_verification(
        current_user=current_user,
        device_id=device_id,
        x_device_id=x_device_id,
        x_device_uid=x_device_uid,
        user_agent=user_agent,
    )

    # 3. Gather and validate all serial numbers across items
    global_seen_serials: set[str] = set()
    cleaned_items_per_product: list[tuple[uuid.UUID, str, list[str], dict[str, str]]] = []

    for item in req.items:
        inward_tp = (item.inward_type or "stock_in").lower()
        if inward_tp not in ("stock_in", "return", "damaged"):
            inward_tp = "stock_in"

        unit_map = item.unit_types or {}
        batch_serials: list[str] = []
        for s in item.serials:
            s_clean = s.strip()
            if not s_clean:
                continue
            if s_clean in global_seen_serials:
                raise HTTPException(
                    status_code=400,
                    detail=f"Duplicate serial number in this batch: '{s_clean}'. Each serial must be unique.",
                )
            global_seen_serials.add(s_clean)
            batch_serials.append(s_clean)

        if not batch_serials:
            raise HTTPException(
                status_code=400,
                detail=f"No valid serial numbers provided for model with ID {item.product_id}.",
            )
        cleaned_items_per_product.append((item.product_id, inward_tp, batch_serials, unit_map))

    if not global_seen_serials:
        raise HTTPException(status_code=400, detail="No valid serial numbers provided in batch.")

    # 4. Lock and query all Products
    product_ids = list({pid for pid, _, _, _ in cleaned_items_per_product})
    prod_res = await db.execute(
        select(Product).where(Product.id.in_(product_ids)).with_for_update()
    )
    products_map = {p.id: p for p in prod_res.scalars().all()}
    for pid in product_ids:
        if pid not in products_map:
            raise HTTPException(status_code=404, detail=f"Product with ID {pid} not found.")
        if not products_map[pid].is_active:
            raise HTTPException(status_code=400, detail=f"Product '{products_map[pid].name}' is deactivated.")

    # 5. Fetch categories for dual-serial check
    cat_ids = list({p.category_id for p in products_map.values() if p.category_id})
    cat_res = await db.execute(select(Category).where(Category.id.in_(cat_ids)))
    categories_map = {c.id: c for c in cat_res.scalars().all()}

    # 5b. Dual-serial validation
    for pid, _, batch_serials, unit_map in cleaned_items_per_product:
        prod = products_map[pid]
        cat = categories_map.get(prod.category_id)
        if cat and cat.has_dual_serial:
            in_cnt = sum(1 for s in batch_serials if unit_map.get(s) == "indoor")
            out_cnt = sum(1 for s in batch_serials if unit_map.get(s) == "outdoor")
            if in_cnt != out_cnt:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Indoor and Outdoor unit counts must match for dual-serial model '{prod.name}'. "
                        f"Scanned: {in_cnt} Indoor unit(s), {out_cnt} Outdoor unit(s)."
                    ),
                )

    # 6. Check pending mobile inward batches & fetch existing serial records
    pending_map = await _find_pending_serial_map(db, candidate_serials=global_seen_serials)
    for s in global_seen_serials:
        hit = pending_map.get(s.upper())
        if hit:
            _, p_name, p_brand, p_model, _ = hit
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Serial '{s}' is already awaiting Admin verification under '{p_brand} {p_name} ({p_model})'.",
            )

    existing_res = await db.execute(
        select(SerialNumber, Product.name.label("product_name"), Product.model.label("product_model"))
        .join(Product, SerialNumber.product_id == Product.id)
        .where(SerialNumber.serial_number.in_(list(global_seen_serials)))
    )
    existing_rows = {row[0].serial_number: row for row in existing_res.all()}

    # Check OutwardLine for previous dispatches
    existing_outward_res = await db.execute(
        select(OutwardLine.serial_text, Shop.name.label("shop_name"))
        .join(Shop, OutwardLine.shop_id == Shop.id)
        .where(
            OutwardLine.serial_text.in_(list(global_seen_serials)),
            OutwardLine.is_cancelled == False,
        )
    )
    already_disp_lines = {row[0]: row[1] for row in existing_outward_res.all()}

    # 7. Type-specific validation for all items
    for pid, inward_tp, batch_serials, _ in cleaned_items_per_product:
        product = products_map[pid]
        if inward_tp == "stock_in":
            for s in batch_serials:
                if s in existing_rows:
                    sn, pname, pmodel = existing_rows[s]
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Serial '{s}' is already registered under '{pname} ({pmodel})'. For returns, select 'Returned Product'.",
                    )
                if s in already_disp_lines:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Serial '{s}' was previously dispatched to '{already_disp_lines[s]}'. For returns, select 'Returned Product'.",
                    )
        elif inward_tp == "return":
            for s in batch_serials:
                if s in existing_rows:
                    sn, pname, pmodel = existing_rows[s]
                    if sn.product_id != product.id:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Cannot return serial '{s}' under this model: it belongs to '{pname} ({pmodel})'.",
                        )
        elif inward_tp == "damaged":
            for s in batch_serials:
                if s in existing_rows:
                    sn, pname, pmodel = existing_rows[s]
                    if sn.product_id != product.id:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Cannot record damaged serial '{s}' under this model: it belongs to '{pname} ({pmodel})'.",
                        )
                    if sn.status == SerialStatus.damaged:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Serial '{s}' is already registered as Damaged.",
                        )

    # 8. Create batches and lines atomically
    created_batches: list[InwardBatch] = []
    created_batch_responses: list[InwardBatchResponse] = []
    total_units_inwarded = 0

    resolved_ts, effective_tx_date = resolve_offline_timestamps(
        req.created_at, req.transaction_date, req.model_fields_set
    )
    ts_kwargs = {"created_at": resolved_ts} if resolved_ts else {}

    for pid, inward_tp, batch_serials, unit_map in cleaned_items_per_product:
        product = products_map[pid]
        cat = categories_map.get(product.category_id)
        pending_payload = (
            [
                {
                    "serial_number": s,
                    "unit_type": unit_map.get(s),
                }
                for s in batch_serials
            ]
            if is_mobile_submission
            else None
        )

        batch = InwardBatch(
            product_id=product.id,
            inward_type=inward_tp,
            invoice_reference=req.invoice_reference.strip() if req.invoice_reference else None,
            transaction_date=effective_tx_date,
            received_by_user_id=current_user.id,
            device_id=device_id,
            quantity=len(batch_serials),
            remarks=req.remarks.strip() if req.remarks else None,
            verification_status="pending" if is_mobile_submission else "verified",
            pending_serials=pending_payload,
            **ts_kwargs,
        )
        db.add(batch)
        await db.flush()
        created_batches.append(batch)

        if is_mobile_submission:
            created_serials = list(batch_serials)
        else:
            created_serials = await _apply_batch_stock_and_lines(
                db=db,
                batch=batch,
                product=product,
                cat=cat,
                inward_type=inward_tp,
                raw_serials=batch_serials,
                unit_types=unit_map,
                existing_rows=existing_rows,
                acting_user_id=current_user.id,
                device_id=device_id,
                remarks=req.remarks,
                ts_kwargs=ts_kwargs,
                resolved_ts=resolved_ts,
            )

        total_units_inwarded += len(batch_serials)

        created_batch_responses.append(
            _build_inward_batch_response(
                batch=batch,
                product=product,
                receiver_name=current_user.full_name,
                cat=cat,
                device_label=device.label if device else None,
                serials=created_serials,
                unit_types=unit_map or None,
            )
        )

    # 9. Audit Log for multi-batch
    batch_ids_str = [str(b.id) for b in created_batches]
    audit = AuditLog(
        user_id=current_user.id,
        device_id=device_id,
        action="INWARD_MULTI_BATCH",
        entity_type="inward_batch",
        entity_id=batch_ids_str[0] if batch_ids_str else None,
        details={
            "client_request_id": req.client_request_id,
            "batch_ids": batch_ids_str,
            "total_units": total_units_inwarded,
            "total_batches": len(created_batches),
            "invoice_reference": req.invoice_reference,
            "verification_status": "pending" if is_mobile_submission else "verified",
        },
        **ts_kwargs,
    )
    db.add(audit)

    # 10. Single atomic commit
    await db.commit()

    # 11. Broadcast WebSockets
    if is_mobile_submission:
        await ws_manager.broadcast("inward_pending", {
            "type": "inward_pending",
            "batch_ids": batch_ids_str,
            "total_units": total_units_inwarded,
        })
    else:
        for pid in product_ids:
            p = products_map[pid]
            await ws_manager.broadcast("stock_updated", {
                "type": "inward",
                "product_id": str(p.id),
                "current_stock_qty": p.current_stock_qty,
                "invoice_reference": req.invoice_reference,
            })

    return InwardMultiBatchResponse(
        batches=created_batch_responses,
        total_units=total_units_inwarded,
        invoice_reference=req.invoice_reference,
        verification_status="pending" if is_mobile_submission else "verified",
        pending_verification=is_mobile_submission,
    )


@router.get("/pending", response_model=list[InwardBatchResponse])
async def list_pending_inward_batches(
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[InwardBatchResponse]:
    """List all mobile inward batches awaiting Admin verification (oldest or newest first)."""
    query = (
        select(
            InwardBatch,
            Product,
            Category,
            User.full_name.label("receiver_name"),
            Device.label.label("device_label"),
        )
        .join(Product, InwardBatch.product_id == Product.id)
        .outerjoin(Category, Product.category_id == Category.id)
        .join(User, InwardBatch.received_by_user_id == User.id)
        .outerjoin(Device, InwardBatch.device_id == Device.id)
        .where(InwardBatch.verification_status == "pending")
        .order_by(InwardBatch.created_at.desc())
    )
    rows = (await db.execute(query)).all()
    responses: list[InwardBatchResponse] = []
    for batch, product, cat, receiver_name, dev_label in rows:
        serials, u_map = _extract_batch_serials_and_units(batch)
        responses.append(
            _build_inward_batch_response(
                batch=batch,
                product=product,
                receiver_name=receiver_name,
                cat=cat,
                device_label=dev_label,
                serials=serials,
                unit_types=u_map,
            )
        )
    return responses


@router.patch("/batches/{batch_id}", response_model=InwardBatchResponse)
async def update_pending_inward_batch(
    batch_id: uuid.UUID,
    req: PendingInwardBatchUpdate,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> InwardBatchResponse:
    """Admin edits a pending mobile inward batch (model mapping, dual/single toggle, serials, remarks)."""
    res = await db.execute(select(InwardBatch).where(InwardBatch.id == batch_id).with_for_update())
    batch = res.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Inward batch not found.")
    if batch.verification_status != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot edit batch because it is already {batch.verification_status}.",
        )

    old_product_id = batch.product_id
    target_product_id = req.product_id or batch.product_id
    prod_res = await db.execute(select(Product).where(Product.id == target_product_id).with_for_update())
    product = prod_res.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Selected product not found.")
    if not product.is_active:
        raise HTTPException(status_code=400, detail="Selected product is deactivated.")

    batch.product_id = product.id

    # Optional model metadata edits (brand / model) before verification
    if req.brand is not None and req.brand.strip():
        product.brand = req.brand.strip().upper()
    if req.model is not None and req.model.strip():
        product.model = req.model.strip().upper()
    if (req.brand is not None and req.brand.strip()) or (req.model is not None and req.model.strip()):
        candidate_name = (
            product.model
            if (product.brand or "").strip().upper() == "PENDING"
            else f"{product.brand} {product.model}".strip()
        )
        dup_res = await db.execute(
            select(Product.id).where(
                func.lower(Product.name) == candidate_name.lower(),
                Product.id != product.id,
            )
        )
        if dup_res.scalar_one_or_none():
            raise HTTPException(
                status_code=409,
                detail=f"Another model named '{candidate_name}' already exists. Reassign this batch to that model instead.",
            )
        product.name = candidate_name

    # Fetch category and optional Dual vs Single toggle
    cat_res = await db.execute(select(Category).where(Category.id == product.category_id))
    cat = cat_res.scalar_one_or_none()
    if req.has_dual_serial is not None and cat is not None and cat.has_dual_serial != req.has_dual_serial:
        from app.api.v1.products import _resolve_category_for_dual_serial

        cat, _ = await _resolve_category_for_dual_serial(db, cat, req.has_dual_serial)
        product.category_id = cat.id

    if req.inward_type is not None:
        itp = req.inward_type.strip().lower()
        if itp not in ("stock_in", "return", "damaged"):
            raise HTTPException(status_code=400, detail="Invalid inward_type.")
        batch.inward_type = itp

    if "invoice_reference" in req.model_fields_set:
        batch.invoice_reference = req.invoice_reference.strip() if req.invoice_reference else None
    if "remarks" in req.model_fields_set:
        batch.remarks = req.remarks.strip() if req.remarks else None

    if req.serials is not None:
        cleaned_items: list[dict[str, Any]] = []
        seen_up: set[str] = set()
        raw_list: list[str] = []
        for item in req.serials:
            sn = item.serial_number.strip()
            if not sn:
                continue
            sn_up = sn.upper()
            if sn_up in seen_up:
                raise HTTPException(status_code=400, detail=f"Duplicate serial number '{sn}' in batch.")
            seen_up.add(sn_up)
            raw_list.append(sn)
            ut = item.unit_type.strip().lower() if item.unit_type else None
            if ut not in (None, "indoor", "outdoor"):
                ut = None
            cleaned_items.append({"serial_number": sn, "unit_type": ut})

        if not cleaned_items:
            raise HTTPException(status_code=400, detail="Batch must contain at least one serial number.")

        await _validate_serials_against_inventory(
            db=db,
            product_id=product.id,
            inward_type=batch.inward_type,
            raw_serials=raw_list,
            exclude_batch_id=batch.id,
        )
        batch.pending_serials = cleaned_items
        batch.quantity = len(cleaned_items)

    audit = AuditLog(
        user_id=admin.id,
        action="INWARD_PENDING_EDITED",
        entity_type="inward_batch",
        entity_id=str(batch.id),
        details={
            "batch_id": str(batch.id),
            "product_id": str(product.id),
            "inward_type": batch.inward_type,
            "quantity": batch.quantity,
        },
    )
    db.add(audit)

    # If reassigned off an unused mobile placeholder MANUAL model, remove that temporary placeholder cleanly
    deleted_placeholder_id: Optional[str] = None
    if req.product_id and req.product_id != old_product_id:
        old_p = (await db.execute(select(Product).where(Product.id == old_product_id))).scalar_one_or_none()
        if (
            old_p
            and (old_p.source or "").upper() == "MANUAL"
            and old_p.current_stock_qty == 0
            and not old_p.has_had_inward
        ):
            from app.models.outward import OutwardBatch
            from app.models.return_ import Return
            from app.models.tally import TallyVoucherItem

            has_other_inw = (
                await db.execute(
                    select(InwardBatch.id).where(
                        InwardBatch.product_id == old_product_id,
                        InwardBatch.id != batch.id,
                    ).limit(1)
                )
            ).scalar_one_or_none()
            has_sn = (
                await db.execute(select(SerialNumber.id).where(SerialNumber.product_id == old_product_id).limit(1))
            ).scalar_one_or_none()
            has_out_l = (
                await db.execute(select(OutwardLine.id).where(OutwardLine.product_id == old_product_id).limit(1))
            ).scalar_one_or_none()
            has_out_b = (
                await db.execute(select(OutwardBatch.id).where(OutwardBatch.product_id == old_product_id).limit(1))
            ).scalar_one_or_none()
            has_ret = (
                await db.execute(select(Return.id).where(Return.product_id == old_product_id).limit(1))
            ).scalar_one_or_none()
            has_tvi = (
                await db.execute(select(TallyVoucherItem.id).where(TallyVoucherItem.product_id == old_product_id).limit(1))
            ).scalar_one_or_none()

            if not any((has_other_inw, has_sn, has_out_l, has_out_b, has_ret, has_tvi)):
                deleted_placeholder_id = str(old_p.id)
                await db.delete(old_p)

    await db.commit()
    await db.refresh(batch)

    if deleted_placeholder_id:
        await ws_manager.broadcast("product_deleted", {"id": deleted_placeholder_id})

    user_res = await db.execute(select(User.full_name).where(User.id == batch.received_by_user_id))
    receiver_name = user_res.scalar_one_or_none() or "Unknown"
    dev_label = None
    if batch.device_id:
        dev_res = await db.execute(select(Device.label).where(Device.id == batch.device_id))
        dev_label = dev_res.scalar_one_or_none()

    await ws_manager.broadcast("inward_pending", {
        "type": "inward_pending_edited",
        "batch_id": str(batch.id),
    })

    serials, u_map = _extract_batch_serials_and_units(batch)
    return _build_inward_batch_response(
        batch=batch,
        product=product,
        receiver_name=receiver_name,
        cat=cat,
        device_label=dev_label,
        serials=serials,
        unit_types=u_map,
    )


@router.post("/batches/{batch_id}/verify", response_model=InwardBatchResponse)
async def verify_pending_inward_batch(
    batch_id: uuid.UUID,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> InwardBatchResponse:
    """Admin verifies a pending mobile inward batch, registering serials and updating product stock."""
    res = await db.execute(select(InwardBatch).where(InwardBatch.id == batch_id).with_for_update())
    batch = res.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Inward batch not found.")
    if batch.verification_status == "verified":
        raise HTTPException(status_code=400, detail="Batch has already been verified.")
    if batch.verification_status == "rejected":
        raise HTTPException(status_code=400, detail="Batch was already rejected.")

    prod_res = await db.execute(select(Product).where(Product.id == batch.product_id).with_for_update())
    product = prod_res.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Associated product not found.")
    if not product.is_active:
        raise HTTPException(status_code=400, detail="Associated product is deactivated. Reassign or reactivate first.")

    if (product.source or "").strip().upper() == "MANUAL" or (product.brand or "").strip().upper() == "PENDING":
        raise HTTPException(
            status_code=400,
            detail=(
                "Cannot verify and add stock for an unresolved New Model. "
                "Please resolve it by selecting the official Tally model (Edit / Map Model -> Latest Tally Stock) first."
            ),
        )

    cat_res = await db.execute(select(Category).where(Category.id == product.category_id))
    cat = cat_res.scalar_one_or_none()

    raw_serials, unit_types = _extract_batch_serials_and_units(batch)
    if not raw_serials:
        raise HTTPException(status_code=400, detail="Pending batch contains no serial numbers.")

    if cat and cat.has_dual_serial:
        in_cnt = sum(1 for s in raw_serials if (unit_types or {}).get(s) == "indoor")
        out_cnt = sum(1 for s in raw_serials if (unit_types or {}).get(s) == "outdoor")
        if in_cnt != out_cnt or (in_cnt + out_cnt) != len(raw_serials):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Dual-serial model '{product.name}' requires equal Indoor and Outdoor units "
                    f"(found {in_cnt} Indoor, {out_cnt} Outdoor out of {len(raw_serials)} total). "
                    "Edit unit labels or switch Dual/Single mode before verifying."
                ),
            )

    existing_rows, _ = await _validate_serials_against_inventory(
        db=db,
        product_id=product.id,
        inward_type=batch.inward_type,
        raw_serials=raw_serials,
        exclude_batch_id=batch.id,
    )

    now_utc = datetime.now(timezone.utc)
    await _apply_batch_stock_and_lines(
        db=db,
        batch=batch,
        product=product,
        cat=cat,
        inward_type=batch.inward_type,
        raw_serials=raw_serials,
        unit_types=unit_types,
        existing_rows=existing_rows,
        acting_user_id=batch.received_by_user_id,
        device_id=batch.device_id,
        remarks=batch.remarks,
        ts_kwargs={},
        resolved_ts=now_utc,
    )

    batch.verification_status = "verified"
    batch.verified_by_user_id = admin.id
    batch.verified_at = now_utc

    audit = AuditLog(
        user_id=admin.id,
        device_id=batch.device_id,
        action="INWARD_VERIFIED",
        entity_type="inward_batch",
        entity_id=str(batch.id),
        details={
            "batch_id": str(batch.id),
            "product_id": str(product.id),
            "product_name": product.name,
            "inward_type": batch.inward_type,
            "quantity": len(raw_serials),
            "new_stock_qty": product.current_stock_qty,
        },
    )
    db.add(audit)
    await db.commit()
    await db.refresh(batch)

    user_res = await db.execute(select(User.full_name).where(User.id == batch.received_by_user_id))
    receiver_name = user_res.scalar_one_or_none() or "Unknown"
    dev_label = None
    if batch.device_id:
        dev_res = await db.execute(select(Device.label).where(Device.id == batch.device_id))
        dev_label = dev_res.scalar_one_or_none()

    await ws_manager.broadcast("stock_updated", {
        "type": "inward",
        "inward_type": batch.inward_type,
        "product_id": str(product.id),
        "current_stock_qty": product.current_stock_qty,
        "quantity": len(raw_serials),
        "invoice_reference": batch.invoice_reference,
    })
    await ws_manager.broadcast("inward_verified", {
        "type": "inward_verified",
        "batch_id": str(batch.id),
        "product_id": str(product.id),
    })

    return _build_inward_batch_response(
        batch=batch,
        product=product,
        receiver_name=receiver_name,
        cat=cat,
        device_label=dev_label,
        serials=raw_serials,
        unit_types=unit_types,
    )


@router.post("/batches/{batch_id}/reject", response_model=InwardBatchResponse)
async def reject_pending_inward_batch(
    batch_id: uuid.UUID,
    req: InwardRejectRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> InwardBatchResponse:
    """Admin rejects a pending mobile inward batch without changing inventory stock."""
    res = await db.execute(select(InwardBatch).where(InwardBatch.id == batch_id).with_for_update())
    batch = res.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Inward batch not found.")
    if batch.verification_status != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot reject batch because it is already {batch.verification_status}.",
        )

    now_utc = datetime.now(timezone.utc)
    batch.verification_status = "rejected"
    batch.verified_by_user_id = admin.id
    batch.verified_at = now_utc
    batch.rejection_reason = req.reason.strip() if req.reason and req.reason.strip() else None

    audit = AuditLog(
        user_id=admin.id,
        device_id=batch.device_id,
        action="INWARD_REJECTED",
        entity_type="inward_batch",
        entity_id=str(batch.id),
        details={
            "batch_id": str(batch.id),
            "product_id": str(batch.product_id),
            "reason": batch.rejection_reason,
        },
    )
    db.add(audit)
    await db.commit()
    await db.refresh(batch)

    prod_res = await db.execute(select(Product).where(Product.id == batch.product_id))
    product = prod_res.scalar_one()
    cat_res = await db.execute(select(Category).where(Category.id == product.category_id))
    cat = cat_res.scalar_one_or_none()
    user_res = await db.execute(select(User.full_name).where(User.id == batch.received_by_user_id))
    receiver_name = user_res.scalar_one_or_none() or "Unknown"
    dev_label = None
    if batch.device_id:
        dev_res = await db.execute(select(Device.label).where(Device.id == batch.device_id))
        dev_label = dev_res.scalar_one_or_none()

    await ws_manager.broadcast("inward_pending", {
        "type": "inward_rejected",
        "batch_id": str(batch.id),
    })

    serials, u_map = _extract_batch_serials_and_units(batch)
    return _build_inward_batch_response(
        batch=batch,
        product=product,
        receiver_name=receiver_name,
        cat=cat,
        device_label=dev_label,
        serials=serials,
        unit_types=u_map,
    )


@router.get("/batches", response_model=list[InwardBatchResponse])
async def list_inward_batches(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    product_id: Optional[uuid.UUID] = Query(None, description="Filter by product"),
    date_from: Optional[date] = Query(None, description="Filter from transaction date"),
    date_to: Optional[date] = Query(None, description="Filter to transaction date"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> list[InwardBatchResponse]:
    """
    List inward batches with product and receiver details.
    """
    query = (
        select(
            InwardBatch,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
            User.full_name.label("receiver_name"),
        )
        .join(Product, InwardBatch.product_id == Product.id)
        .join(User, InwardBatch.received_by_user_id == User.id)
        .order_by(InwardBatch.transaction_date.desc(), InwardBatch.created_at.desc())
        .limit(limit)
        .offset(offset)
    )

    if product_id:
        query = query.where(InwardBatch.product_id == product_id)
    if date_from:
        query = query.where(InwardBatch.transaction_date >= date_from)
    if date_to:
        query = query.where(InwardBatch.transaction_date <= date_to)

    result = await db.execute(query)
    rows = result.all()

    responses = []
    for b, p_name, p_brand, p_model, u_name in rows:
        responses.append(
            InwardBatchResponse(
                id=b.id,
                product_id=b.product_id,
                product_name=p_name,
                brand=p_brand,
                model=p_model,
                inward_type=b.inward_type,
                invoice_reference=b.invoice_reference,
                transaction_date=b.transaction_date,
                quantity=b.quantity,
                received_by_user_id=b.received_by_user_id,
                received_by_name=u_name,
                device_id=b.device_id,
                remarks=b.remarks,
                created_at=b.created_at,
                serials=[],
                verification_status=b.verification_status,
                verified_by_user_id=b.verified_by_user_id,
                verified_at=b.verified_at,
                rejection_reason=b.rejection_reason,
            )
        )
    return responses


@router.get("/batches/{batch_id}", response_model=InwardBatchResponse)
async def get_inward_batch(
    batch_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> InwardBatchResponse:
    """
    Get a single inward batch with the full list of serial numbers included in it.
    """
    query = (
        select(
            InwardBatch,
            Product,
            Category,
            User.full_name.label("receiver_name"),
            Device.label.label("device_label"),
        )
        .join(Product, InwardBatch.product_id == Product.id)
        .outerjoin(Category, Product.category_id == Category.id)
        .join(User, InwardBatch.received_by_user_id == User.id)
        .outerjoin(Device, InwardBatch.device_id == Device.id)
        .where(InwardBatch.id == batch_id)
    )
    result = await db.execute(query)
    row = result.first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inward batch not found.")

    b, prod, cat, u_name, dev_label = row

    serials_res = await db.execute(
        select(SerialNumber.serial_number, SerialNumber.unit_type)
        .join(InwardLine, SerialNumber.id == InwardLine.serial_number_id)
        .where(InwardLine.batch_id == batch_id)
        .order_by(SerialNumber.serial_number.asc())
    )
    serials_list, u_map = _extract_batch_serials_and_units(b, serials_res.all())

    return _build_inward_batch_response(
        batch=b,
        product=prod,
        receiver_name=u_name,
        cat=cat,
        device_label=dev_label,
        serials=serials_list,
        unit_types=u_map,
    )