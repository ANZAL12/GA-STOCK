import base64
from datetime import date, datetime, timezone
from typing import Annotated, Any, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1.reports import query_stock_by_category_items, query_stock_by_model_items
from app.core.timezone import format_ist_datetime, format_ist_time, now_ist, today_ist
from app.database import get_db
from app.models.category import Category
from app.models.enums import HistoryAction, SerialStatus
from app.models.history import SerialHistory
from app.models.inward import InwardBatch, InwardLine
from app.models.outward import OutwardBatch, OutwardLine
from app.models.product import Product
from app.models.serial import SerialNumber
from app.models.shop import Shop
from app.models.user import User
from app.services.exporter import (
    export_bill_to_pdf,
    export_inward_register_to_pdf,
    export_stock_report_to_excel,
    export_stock_report_to_pdf,
    export_to_excel,
    export_to_pdf,
)
from app.services.print_service import PrintService

router = APIRouter(prefix="/print", tags=["print"])


class PrintBillRequest(BaseModel):
    bill_number: str = Field(..., description="Bill Number or delivery reference to print")
    is_cancelled: Optional[bool] = Field(None, description="Whether to print the cancelled version if multiple exist")
    printer_name: Optional[str] = Field(None, description="Office PC printer name. If null, default is used.")
    dry_run: bool = Field(False, description="If true, verifies PDF rendering and printer DC without spooling paper.")


class PrintReportRequest(BaseModel):
    report_type: str = Field(
        ...,
        description="One of: 'today_inward_serials', 'stock_by_model', 'stock_by_category', 'stock_out', 'unmatched_outward', 'damaged', 'today_summary'",
    )
    printer_name: Optional[str] = Field(None, description="Office PC printer name. If null, default is used.")
    category_id: Optional[uuid.UUID] = None
    category_ids: Optional[list[uuid.UUID]] = None
    shop_id: Optional[uuid.UUID] = None
    product_id: Optional[uuid.UUID] = None
    product_ids: Optional[list[uuid.UUID]] = None
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    inward_type: Optional[str] = None
    is_matched: Optional[bool] = None
    available_only: bool = False
    dry_run: bool = Field(False, description="If true, verifies PDF rendering and printer DC without spooling paper.")


class PrintRawPdfRequest(BaseModel):
    pdf_base64: str = Field(..., description="Base64 encoded PDF binary data")
    printer_name: Optional[str] = Field(None, description="Target printer name")
    job_name: Optional[str] = Field("Office Print Job", description="Name for the print spooler")
    dry_run: bool = Field(False, description="If true, verifies PDF rendering and printer DC without spooling paper.")


class PrintTestRequest(BaseModel):
    printer_name: Optional[str] = None
    dry_run: bool = Field(False, description="If true, verifies PDF rendering and printer DC without spooling paper.")


@router.get("/printers")
async def get_office_printers(
    current_user: Annotated[User, Depends(get_current_user)],
):
    """
    List all printers connected and installed on the Office PC.
    Shows the default printer and connection status for Tailscale clients.
    """
    printers = PrintService.get_printers()
    default_printer = PrintService.get_default_printer_name()
    return {
        "printers": printers,
        "default_printer": default_printer,
        "server_time": now_ist().isoformat(),
        "tailscale_ready": True,
    }


async def _collect_godown_report_data(
    payload: PrintReportRequest,
    current_user: User,
    db: AsyncSession,
    *,
    action_label: str = "Printed",
) -> dict[str, Any]:
    """Shared report query builder used for both A4 PDF and Excel (.xlsx) downloads."""
    rtype = payload.report_type.lower().strip()
    subtitle = f"Global Agencies Godown Management  •  {action_label} by {current_user.full_name}"

    if rtype in ("today_inward_serials", "today_inward_by_model", "inward_serials"):
        today = today_ist()
        target_date_from = payload.date_from or today
        target_date_to = payload.date_to or today
        if target_date_from == target_date_to:
            report_title = f"INWARD SERIAL REGISTER - {target_date_from.strftime('%d %b %Y').upper()}"
        else:
            report_title = f"INWARD SERIAL REGISTER - {target_date_from.strftime('%d %b %Y').upper()} TO {target_date_to.strftime('%d %b %Y').upper()}"

        query = (
            select(
                InwardBatch, InwardLine, SerialNumber, Product,
                Category.name.label("category_name"), User.full_name.label("receiver_name"),
            )
            .join(InwardLine, InwardBatch.id == InwardLine.batch_id)
            .join(SerialNumber, InwardLine.serial_number_id == SerialNumber.id)
            .join(Product, InwardBatch.product_id == Product.id)
            .join(Category, Product.category_id == Category.id)
            .join(User, InwardBatch.received_by_user_id == User.id)
            .where(
                or_(
                    InwardBatch.transaction_date.between(target_date_from, target_date_to),
                    func.date(func.timezone("Asia/Kolkata", InwardBatch.created_at)).between(target_date_from, target_date_to),
                )
            )
            .order_by(Product.brand.asc(), Product.model.asc(), InwardBatch.created_at.asc(), SerialNumber.serial_number.asc())
        )
        if payload.product_id:
            query = query.where(InwardBatch.product_id == payload.product_id)
        if payload.category_id:
            query = query.where(Product.category_id == payload.category_id)
        if getattr(payload, "inward_type", None):
            query = query.where(InwardBatch.inward_type == payload.inward_type)

        db_rows = (await db.execute(query)).all()
        groups_map: dict[uuid.UUID, dict[str, Any]] = {}
        stock_in_cnt = returns_cnt = damaged_cnt = 0
        flat_rows: list[list[Any]] = []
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
            groups_map[prod.id]["serials"].append({
                "serial_number": sn.serial_number,
                "unit_type": sn.unit_type or "-",
                "inward_type": inw_label,
                "reference": b.invoice_reference or "-",
                "time": time_str,
                "received_by": u_name,
            })
            flat_rows.append([
                idx, prod.brand, prod.model, sn.serial_number,
                sn.unit_type or "-", inw_label, b.invoice_reference or "-", time_str, u_name,
            ])

        model_groups = list(groups_map.values())
        filter_desc = "All Models"
        if payload.product_id and model_groups:
            filter_desc = f"{model_groups[0]['brand']} {model_groups[0]['model']}"
        elif payload.product_id:
            p_obj = (await db.execute(select(Product).where(Product.id == payload.product_id))).scalar_one_or_none()
            if p_obj:
                filter_desc = f"{p_obj.brand} {p_obj.model}"

        return {
            "kind": "inward",
            "report_title": report_title,
            "subtitle": subtitle,
            "filter_desc": filter_desc,
            "model_groups": model_groups,
            "totals": {
                "total_models": len(model_groups),
                "total_serials": len(db_rows),
                "stock_in": stock_in_cnt,
                "returns": returns_cnt,
                "damaged": damaged_cnt,
            },
            "headers": ["#", "Brand", "Model", "Serial Number", "Unit", "Inward Type", "Reference", "Time", "Received By"],
            "rows": flat_rows,
            "records_count": len(db_rows),
        }

    if rtype == "stock_by_model":
        report_title = "Godown Available Stock by Model Report" if payload.available_only else "Godown Stock by Model Report"
        items = await query_stock_by_model_items(
            db,
            category_id=payload.category_id,
            category_ids=payload.category_ids,
            product_id=payload.product_id,
            product_ids=payload.product_ids,
            available_only=payload.available_only,
            include_serials=True,
        )
        selected_pids_count = len(set([*(payload.product_ids or []), *([payload.product_id] if payload.product_id else [])]))
        selected_cids_count = len(set([*(payload.category_ids or []), *([payload.category_id] if payload.category_id else [])]))
        filter_parts = ["Available Only" if payload.available_only else "All Models"]
        if selected_cids_count > 1:
            filter_parts.append(f"{selected_cids_count} Categories")
        elif selected_cids_count == 1 and items:
            filter_parts.append(f"Category: {items[0].category_name}")
        if selected_pids_count > 1:
            filter_parts.append(f"{len(items)} Selected Models")
        elif selected_pids_count == 1 and items:
            filter_parts.append(f"Model: {items[0].brand} {items[0].model}")
        return {
            "kind": "stock",
            "mode": "model",
            "report_title": report_title,
            "subtitle": subtitle,
            "filter_desc": " | ".join(filter_parts),
            "model_rows": [i.model_dump() for i in items],
            "category_rows": None,
            "records_count": len(items),
        }

    if rtype == "stock_by_category":
        report_title = "Godown Available Stock by Category Report" if payload.available_only else "Godown Stock by Category Report"
        cat_items = await query_stock_by_category_items(
            db,
            category_id=payload.category_id,
            category_ids=payload.category_ids,
            available_only=payload.available_only,
        )
        model_items = await query_stock_by_model_items(
            db,
            category_id=payload.category_id,
            category_ids=payload.category_ids,
            available_only=payload.available_only,
            include_serials=True,
        )
        filter_parts = ["Available Only" if payload.available_only else "All Categories"]
        if payload.category_id and cat_items:
            filter_parts.append(f"Category: {cat_items[0].category_name}")
        return {
            "kind": "stock",
            "mode": "category",
            "report_title": report_title,
            "subtitle": subtitle,
            "filter_desc": " | ".join(filter_parts),
            "model_rows": [i.model_dump() for i in model_items],
            "category_rows": [c.model_dump() for c in cat_items],
            "records_count": len(cat_items),
        }

    if rtype in ("stock_out", "unmatched_outward"):
        is_unmatched_only = (rtype == "unmatched_outward") or (payload.is_matched is False)
        report_title = "Unmatched Outward Dispatches" if is_unmatched_only else "Stock Out Dispatch Report"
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
        if payload.shop_id:
            query = query.where(OutwardLine.shop_id == payload.shop_id)
        if payload.product_id:
            query = query.where(OutwardLine.product_id == payload.product_id)
        if payload.date_from:
            query = query.where(OutwardLine.transaction_date >= payload.date_from)
        if payload.date_to:
            query = query.where(OutwardLine.transaction_date <= payload.date_to)
        if is_unmatched_only:
            query = query.where(OutwardLine.is_matched == False)
        elif payload.is_matched is not None:
            query = query.where(OutwardLine.is_matched == payload.is_matched)

        rows: list[list[Any]] = []
        for l, p_name, p_brand, p_model, s_name, s_city, del_ref, u_name in (await db.execute(query)).all():
            label = "Flagged" if l.is_flagged_for_review else ("Matched" if l.is_matched else "Recorded only")
            s_text = f"{l.serial_text} ({l.unit_type.capitalize()})" if l.unit_type else l.serial_text
            dt_str = format_ist_datetime(l.created_at, "%d %b %Y, %I:%M %p") if l.created_at else str(l.transaction_date)
            rows.append([dt_str, s_text, p_name, f"{s_name} ({s_city})", del_ref or "-", label, u_name])
        return {
            "kind": "table",
            "report_title": report_title,
            "subtitle": subtitle,
            "headers": ["Date & Time", "Serial Number", "Product Model", "Destination Shop", "Delivery Ref", "Status", "Dispatcher"],
            "rows": rows,
            "col_widths": [75.0, 85.0, 110.0, 95.0, 60.0, 48.0, 65.0],
            "records_count": len(rows),
        }

    if rtype == "damaged":
        report_title = "Damaged & Under Repair Stock Report"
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
        if payload.product_id:
            query = query.where(SerialNumber.product_id == payload.product_id)
        if payload.date_from:
            query = query.where(func.date(func.timezone("Asia/Kolkata", SerialNumber.updated_at)) >= payload.date_from)
        if payload.date_to:
            query = query.where(func.date(func.timezone("Asia/Kolkata", SerialNumber.updated_at)) <= payload.date_to)

        rows = []
        for sn, p_name, p_brand, p_model, s_name in (await db.execute(query)).all():
            sn_text = f"{sn.serial_number} ({sn.unit_type.capitalize()})" if sn.unit_type else sn.serial_number
            date_marked = format_ist_datetime(sn.updated_at, "%d %b %Y") if sn.updated_at else "-"
            rows.append([sn_text, p_name, p_brand, p_model, sn.status.value.replace("_", " ").title(), s_name or "Godown", date_marked])
        return {
            "kind": "table",
            "report_title": report_title,
            "subtitle": subtitle,
            "headers": ["Serial Number", "Product", "Brand", "Model", "Condition", "Location/Shop", "Date Marked"],
            "rows": rows,
            "col_widths": [85.0, 105.0, 55.0, 65.0, 65.0, 95.0, 68.0],
            "records_count": len(rows),
        }

    if rtype in ("today_summary", "operations_summary"):
        today = today_ist()
        target_date_from = payload.date_from or today
        target_date_to = payload.date_to or today
        if target_date_from == target_date_to:
            report_title = f"Godown Operations Summary - {target_date_from.strftime('%d %b %Y').upper()}"
        else:
            report_title = f"Operations Summary - {target_date_from.strftime('%d %b %Y').upper()} TO {target_date_to.strftime('%d %b %Y').upper()}"

        res_in = await db.execute(
            select(InwardBatch, Product.name.label("p_name"), User.full_name.label("u_name"))
            .join(Product, InwardBatch.product_id == Product.id)
            .join(User, InwardBatch.received_by_user_id == User.id)
            .where(
                or_(
                    InwardBatch.transaction_date.between(target_date_from, target_date_to),
                    func.date(func.timezone("Asia/Kolkata", InwardBatch.created_at)).between(target_date_from, target_date_to),
                )
            )
            .order_by(InwardBatch.created_at.asc())
        )
        res_out = await db.execute(
            select(OutwardBatch, Shop.name.label("s_name"), User.full_name.label("u_name"))
            .join(Shop, OutwardBatch.shop_id == Shop.id)
            .join(User, OutwardBatch.dispatched_by_user_id == User.id)
            .where(
                or_(
                    OutwardBatch.transaction_date.between(target_date_from, target_date_to),
                    func.date(func.timezone("Asia/Kolkata", OutwardBatch.created_at)).between(target_date_from, target_date_to),
                )
            )
            .order_by(OutwardBatch.created_at.asc())
        )
        rows = []
        for b, p_name, u_name in res_in.all():
            rows.append(["INWARD", b.invoice_reference or f"Inward #{str(b.id)[:8]}", p_name, str(b.quantity), f"{u_name} ({format_ist_time(b.created_at)})"])
        for b, s_name, u_name in res_out.all():
            rows.append(["DISPATCH", b.bill_number or f"Dispatch #{str(b.id)[:8]}", s_name, str(b.quantity), f"{u_name} ({format_ist_time(b.created_at)})"])
        return {
            "kind": "table",
            "report_title": report_title,
            "subtitle": subtitle,
            "headers": ["Type", "Reference", "Item / Destination", "Quantity", "User / Time"],
            "rows": rows,
            "col_widths": [60.0, 95.0, 195.0, 50.0, 138.0],
            "records_count": len(rows),
        }

    raise HTTPException(
        status_code=400,
        detail=f"Unsupported report_type '{payload.report_type}'. Choose today_inward_serials, stock_by_model, stock_by_category, stock_out, unmatched_outward, damaged, or today_summary.",
    )


async def build_godown_report_pdf(
    payload: PrintReportRequest,
    current_user: User,
    db: AsyncSession,
) -> tuple[str, bytes, int]:
    """
    Builds the exact A4 PDF report matching ReportLab templates.
    Returns (report_title, pdf_bytes, records_count).
    """
    data = await _collect_godown_report_data(payload, current_user, db, action_label="Printed")
    if data["kind"] == "inward":
        pdf_bytes = export_inward_register_to_pdf(
            title=data["report_title"],
            subtitle=data["subtitle"],
            filter_desc=data["filter_desc"],
            model_groups=data["model_groups"],
            totals=data["totals"],
        )
    elif data["kind"] == "stock":
        pdf_bytes = export_stock_report_to_pdf(
            title=data["report_title"],
            subtitle=data["subtitle"],
            mode=data["mode"],
            model_rows=data["model_rows"],
            category_rows=data["category_rows"],
            filter_desc=data["filter_desc"],
        )
    else:
        pdf_bytes = export_to_pdf(
            data["report_title"],
            data["subtitle"],
            data["headers"],
            data["rows"],
            col_widths=data["col_widths"],
        )
    return data["report_title"], pdf_bytes, data["records_count"]


async def build_godown_report_excel(
    payload: PrintReportRequest,
    current_user: User,
    db: AsyncSession,
) -> tuple[str, bytes]:
    """Builds the Excel (.xlsx) workbook for any Godown report type."""
    data = await _collect_godown_report_data(payload, current_user, db, action_label="Exported")
    if data["kind"] == "stock":
        xlsx_bytes = export_stock_report_to_excel(
            title=data["report_title"],
            subtitle=data["subtitle"],
            mode=data["mode"],
            model_rows=data["model_rows"],
            category_rows=data["category_rows"],
            filter_desc=data["filter_desc"],
        )
    else:
        xlsx_bytes = export_to_excel(
            data["report_title"],
            data["headers"],
            data["rows"],
        )
    return data["report_title"], xlsx_bytes


@router.post("/godown-report/excel")
async def export_godown_report_excel(
    payload: PrintReportRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Download any Godown report as an Excel (.xlsx) workbook using exact report filters."""
    report_title, xlsx_bytes = await build_godown_report_excel(payload, current_user, db)
    filename = f"{report_title.replace(' ', '_')}_{date.today()}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/godown-report/preview")
async def preview_godown_report(
    payload: PrintReportRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Generate Godown Report and immediately return the exact A4 PDF bytes for in-app mobile preview.
    Staff can inspect the exact A4 layout before printing.
    """
    report_title, pdf_bytes, records_count = await build_godown_report_pdf(payload, current_user, db)
    filename = f"{report_title.replace(' ', '_')}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-Records-Count": str(records_count),
            "X-Report-Title": report_title,
        },
    )


@router.post("/godown-report")
async def print_godown_report(
    payload: PrintReportRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Generate Godown Report and immediately print it to the office PC printer over Tailscale.
    """
    report_title, pdf_bytes, records_count = await build_godown_report_pdf(payload, current_user, db)
    job_name = report_title if "INWARD SERIAL REGISTER" in report_title else f"{report_title} - {date.today()}"
    try:
        print_res = await PrintService.print_pdf(
            pdf_bytes=pdf_bytes,
            printer_name=payload.printer_name,
            job_name=job_name,
            dry_run=payload.dry_run,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Print error on Office PC: {str(e)}")

    return {
        "success": True,
        "message": f"Successfully sent '{report_title}' ({records_count} records) to '{print_res['printer']}' on Office PC.",
        "printer": print_res["printer"],
        "pages": print_res.get("pages", 1),
        "job_name": job_name,
        "records_count": records_count,
    }


@router.post("/raw-pdf")
async def print_raw_pdf(
    payload: PrintRawPdfRequest,
    current_user: Annotated[User, Depends(get_current_user)],
):
    """
    Print any raw base64-encoded PDF (e.g. customer bill or custom report) to the office PC printer.
    """
    try:
        pdf_bytes = base64.b64decode(payload.pdf_base64)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid base64 payload: {e}")

    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="Empty PDF content provided.")

    try:
        print_res = await PrintService.print_pdf(
            pdf_bytes=pdf_bytes,
            printer_name=payload.printer_name,
            job_name=payload.job_name or "Mobile Tailscale Print Job",
            dry_run=payload.dry_run,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Print error on Office PC: {str(e)}")

    return {
        "success": True,
        "message": f"Successfully printed document to '{print_res['printer']}' on Office PC.",
        "printer": print_res["printer"],
        "pages": print_res.get("pages", 1),
    }


@router.post("/test")
async def print_test_slip(
    payload: PrintTestRequest,
    current_user: Annotated[User, Depends(get_current_user)],
):
    """
    Print a test slip on the Office PC to verify Tailscale connectivity and printer readiness.
    """
    now_str = format_ist_datetime(now_ist(), "%d-%b-%Y %I:%M:%S %p")
    target_printer = payload.printer_name or PrintService.get_default_printer_name() or "Default Printer"
    headers = ["Parameter", "Office PC Print Server Status"]
    rows = [
        ["Connection Mode", "Tailscale Mesh VPN"],
        ["Client User", current_user.full_name],
        ["Target Printer", target_printer],
        ["Host System", "Windows (Office Primary Terminal)"],
        ["Timestamp", now_str],
        ["Status", "OK - Ready to Spool Godown Reports & Bills"],
    ]
    pdf_bytes = export_to_pdf(
        "Tailscale Print Server Test",
        "Global Agencies Godown Management System",
        headers,
        rows,
    )

    try:
        print_res = await PrintService.print_pdf(
            pdf_bytes=pdf_bytes,
            printer_name=payload.printer_name,
            job_name="Print Server Test Slip",
            dry_run=payload.dry_run,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Test print error: {str(e)}")

    return {
        "success": True,
        "message": f"Test slip sent to '{print_res['printer']}' on Office PC.",
        "printer": print_res["printer"],
        "timestamp": now_str,
    }


@router.post("/bill")
async def print_bill(
    payload: PrintBillRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Print an outward bill / delivery challan directly to the Office PC printer.
    """
    from app.api.v1.outward import get_outward_bill_detail
    clean_b_num = payload.bill_number.strip()
    bill_detail = await get_outward_bill_detail(
        bill_number=clean_b_num,
        current_user=current_user,
        db=db,
        cancelled=payload.is_cancelled,
    )

    # Render professional Delivery Challan PDF bytes
    bill_dict = bill_detail.model_dump()
    pdf_bytes = export_bill_to_pdf(bill_dict)

    job_name = f"Delivery Challan - {clean_b_num}"
    try:
        print_res = await PrintService.print_pdf(
            pdf_bytes=pdf_bytes,
            printer_name=payload.printer_name,
            job_name=job_name,
            dry_run=payload.dry_run,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Print error on Office PC: {str(e)}")

    return {
        "success": True,
        "message": f"Successfully sent Challan '{clean_b_num}' ({bill_detail.total_units} units) to '{print_res['printer']}' on Office PC.",
        "printer": print_res["printer"],
        "pages": print_res.get("pages", 1),
        "bill_number": clean_b_num,
        "total_units": bill_detail.total_units,
    }
