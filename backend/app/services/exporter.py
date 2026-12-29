import csv
import io
import os
from datetime import datetime
from typing import Any, Optional
from xml.sax.saxutils import escape as xml_escape

from app.core.timezone import format_ist_datetime, now_ist

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape, A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, Image, KeepTogether
from reportlab.pdfgen import canvas


def _find_logo_path() -> Optional[str]:
    """Locate company logo file for report headers."""
    assets_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets")
    candidates = [
        os.path.join(assets_dir, "logo.png"),
        os.path.join("a:/GA STOCK/mobile/assets/images/logo.png"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _get_logo_widget(size: float = 32.0) -> Optional[Image]:
    """Load company logo image for PDF report headers."""
    path = _find_logo_path()
    if path:
        try:
            return Image(path, width=size, height=size)
        except Exception:
            pass
    return None


def _build_standard_pdf_header(
    title: str,
    subtitle: str,
    content_width: float = 538.0,
) -> Table:
    """Standard monochrome header block with company logo, title, and timestamp."""
    styles = getSampleStyleSheet()
    org_style = ParagraphStyle(
        "StdOrg",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=10.5,
        textColor=colors.black,
    )
    title_style = ParagraphStyle(
        "StdTitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=12.5,
        leading=15,
        textColor=colors.black,
    )
    sub_style = ParagraphStyle(
        "StdSub",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=9.5,
        textColor=colors.HexColor("#333333"),
    )

    gen_time = format_ist_datetime(now_ist())
    text_block = [
        Paragraph("GLOBAL AGENCIES  •  CENTRAL WAREHOUSE", org_style),
        Paragraph(xml_escape(title), title_style),
        Paragraph(f"{xml_escape(subtitle)}  |  Generated: {gen_time}", sub_style),
    ]

    logo = _get_logo_widget(34.0)
    if logo is not None:
        header_tbl = Table([[logo, text_block]], colWidths=[42.0, content_width - 42.0], hAlign="LEFT")
    else:
        header_tbl = Table([[text_block]], colWidths=[content_width], hAlign="LEFT")

    header_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, -1), 0.75, colors.black),
    ]))
    return header_tbl



def export_to_csv(headers: list[str], rows: list[list[Any]]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([str(item) if item is not None else "" for item in row])
    return output.getvalue().encode("utf-8")


def export_to_excel(sheet_title: str, headers: list[str], rows: list[list[Any]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]  # Excel max sheet title is 31 chars

    # Standard monochrome styling for universal printing
    header_fill = PatternFill(start_color="E5E7EB", end_color="E5E7EB", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="000000")
    thin_side = Side(border_style="thin", color="9CA3AF")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    alt_fill = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")

    # Header Row
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 28

    # Data Rows
    for row_idx, row_data in enumerate(rows, start=2):
        ws.append([str(v) if v is not None else "" for v in row_data])
        ws.row_dimensions[row_idx].height = 20
        use_alt = (row_idx % 2 == 0)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.font = Font(name="Calibri", size=10)
            cell.border = border
            if use_alt:
                cell.fill = alt_fill

    # Auto-fit column widths
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val_str = str(cell.value or "")
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = max(max_len + 3, 12)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _attach_excel_logo(ws: Any, anchor: str = "A1", size_px: int = 46) -> list[io.BytesIO]:
    """Attach company logo into an Excel worksheet if Pillow and logo exist."""
    keep_streams: list[io.BytesIO] = []
    logo_path = _find_logo_path()
    if not logo_path:
        return keep_streams
    try:
        from PIL import Image as PILImage
        from openpyxl.drawing.image import Image as XLImage

        pil_img = PILImage.open(logo_path)
        pil_img = pil_img.resize((size_px, size_px))
        img_stream = io.BytesIO()
        pil_img.save(img_stream, format="PNG")
        img_stream.seek(0)
        keep_streams.append(img_stream)
        xl_img = XLImage(img_stream)
        xl_img.width = size_px
        xl_img.height = size_px
        ws.add_image(xl_img, anchor)
    except Exception:
        pass
    return keep_streams


def export_stock_report_to_excel(
    title: str,
    subtitle: str,
    mode: str,
    model_rows: list[dict[str, Any]],
    category_rows: Optional[list[dict[str, Any]]] = None,
    filter_desc: str = "All",
) -> bytes:
    """
    Renders a monochrome Excel workbook with company logo, stacked Model -> Serials layout
    on Sheet 1 ('Stock & Serials') and a flat tabular summary on Sheet 2 ('Summary').
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Stock & Serials"
    ws.views.sheetView[0].showGridLines = True

    thin_gray = Side(border_style="thin", color="6B7280")
    thick_black = Side(border_style="medium", color="000000")
    box_border = Border(left=thin_gray, right=thin_gray, top=thin_gray, bottom=thin_gray)
    header_box = Border(left=thick_black, right=thick_black, top=thick_black, bottom=thick_black)

    fill_cat = PatternFill(start_color="D1D5DB", end_color="D1D5DB", fill_type="solid")
    fill_model = PatternFill(start_color="EAEAEA", end_color="EAEAEA", fill_type="solid")
    fill_head = PatternFill(start_color="E5E7EB", end_color="E5E7EB", fill_type="solid")

    font_org = Font(name="Calibri", size=10, bold=True, color="000000")
    font_title = Font(name="Calibri", size=14, bold=True, color="000000")
    font_sub = Font(name="Calibri", size=9, color="333333")
    font_cat = Font(name="Calibri", size=11, bold=True, color="000000")
    font_model = Font(name="Calibri", size=11, bold=True, color="000000")
    font_serial = Font(name="Courier New", size=11, bold=True, color="000000")
    font_th = Font(name="Calibri", size=10, bold=True, color="000000")
    font_td = Font(name="Calibri", size=10, color="000000")
    font_muted = Font(name="Calibri", size=10, italic=True, color="4B5563")

    kept_streams = _attach_excel_logo(ws, "A1", size_px=48)

    ws["B1"] = "GLOBAL AGENCIES  •  CENTRAL WAREHOUSE"
    ws["B1"].font = font_org
    ws["B2"] = title
    ws["B2"].font = font_title
    ws["B3"] = f"{subtitle}  |  Filter: {filter_desc}  |  Generated: {format_ist_datetime(now_ist())}"
    ws["B3"].font = font_sub
    ws.row_dimensions[1].height = 18
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 16

    row_cursor = 5

    # Summary totals bar
    tot_models = len(model_rows)
    tot_qty = sum(int(m.get("current_stock_qty") or 0) for m in model_rows)
    tot_sn = sum(int(m.get("available_count") or 0) for m in model_rows)
    ws.cell(row=row_cursor, column=1, value="Summary").font = font_th
    ws.cell(row=row_cursor, column=2, value=f"Models: {tot_models}").font = font_th
    ws.cell(row=row_cursor, column=3, value=f"Stock Qty: {tot_qty}").font = font_th
    ws.cell(row=row_cursor, column=4, value=f"Available Serials: {tot_sn}").font = font_th
    for c in range(1, 5):
        cell = ws.cell(row=row_cursor, column=c)
        cell.fill = fill_head
        cell.border = box_border
        cell.alignment = Alignment(vertical="center")
    ws.row_dimensions[row_cursor].height = 22
    row_cursor += 2

    if mode == "category" and category_rows:
        ws.cell(row=row_cursor, column=1, value="1. Category Stock Summary").font = font_cat
        row_cursor += 1
        c_headers = ["#", "Category", "Total Models", "In-Stock Models", "Stock Qty", "Available Serials", "Dispatched", "Damaged"]
        for c_idx, h in enumerate(c_headers, start=1):
            cell = ws.cell(row=row_cursor, column=c_idx, value=h)
            cell.font = font_th
            cell.fill = fill_head
            cell.border = box_border
            cell.alignment = Alignment(horizontal="center" if c_idx != 2 else "left", vertical="center")
        ws.row_dimensions[row_cursor].height = 22
        row_cursor += 1

        for idx, c in enumerate(category_rows, start=1):
            vals = [
                idx,
                c.get("category_name") or "-",
                c.get("total_models", 0),
                c.get("in_stock_models", 0),
                c.get("current_stock_qty", 0),
                c.get("available_count", 0),
                c.get("dispatched_count", 0),
                c.get("damaged_count", 0),
            ]
            for c_idx, v in enumerate(vals, start=1):
                cell = ws.cell(row=row_cursor, column=c_idx, value=v)
                cell.font = font_th if c_idx in (2, 5) else font_td
                cell.border = box_border
                cell.alignment = Alignment(horizontal="center" if c_idx != 2 else "left", vertical="center")
            ws.row_dimensions[row_cursor].height = 19
            row_cursor += 1
        row_cursor += 1

    def _write_model_blocks(subset: list[dict[str, Any]], show_cat: bool) -> None:
        nonlocal row_cursor
        if not subset:
            ws.cell(row=row_cursor, column=1, value="No stock items found matching criteria").font = font_muted
            row_cursor += 1
            return

        for m_idx, m in enumerate(subset, start=1):
            brand = (m.get("brand") or "").strip()
            model = (m.get("model") or "").strip()
            pname = (m.get("name") or "").strip()
            cat_name = (m.get("category_name") or "-").strip()
            sqty = int(m.get("current_stock_qty") or 0)
            serials = m.get("available_serials") or []

            model_label = f"{brand} - {model}".strip(" -") or pname or "Model"
            if pname and pname.lower() not in (model_label.lower(), f"{brand} {model}".strip().lower(), model.lower()):
                model_label = f"{model_label} ({pname})"
            if show_cat:
                model_label = f"{model_label}  [{cat_name}]"

            ws.cell(row=row_cursor, column=1, value=m_idx).alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(row=row_cursor, column=2, value=model_label).alignment = Alignment(horizontal="left", vertical="center")
            ws.merge_cells(start_row=row_cursor, start_column=2, end_row=row_cursor, end_column=3)
            ws.cell(row=row_cursor, column=4, value=f"Stock Qty: {sqty}  |  Serials: {len(serials)}").alignment = Alignment(horizontal="right", vertical="center")
            for c_i in range(1, 5):
                c_obj = ws.cell(row=row_cursor, column=c_i)
                c_obj.fill = fill_model
                c_obj.font = font_model
                c_obj.border = header_box
            ws.row_dimensions[row_cursor].height = 24
            row_cursor += 1

            if serials:
                for off in range(0, len(serials), 3):
                    chunk = serials[off : off + 3]
                    ws.cell(row=row_cursor, column=1, value="").border = box_border
                    for s_col in range(3):
                        val = chunk[s_col] if s_col < len(chunk) else ""
                        scell = ws.cell(row=row_cursor, column=2 + s_col, value=val)
                        scell.font = font_serial
                        scell.border = box_border
                        scell.alignment = Alignment(horizontal="left", vertical="center")
                    ws.row_dimensions[row_cursor].height = 21
                    row_cursor += 1
            else:
                ws.cell(row=row_cursor, column=1, value="").border = box_border
                ws.merge_cells(start_row=row_cursor, start_column=2, end_row=row_cursor, end_column=4)
                empty_cell = ws.cell(row=row_cursor, column=2, value=f"No scanned serial numbers in stock (Stock Qty: {sqty})")
                empty_cell.font = font_muted
                for c_i in range(2, 5):
                    ws.cell(row=row_cursor, column=c_i).border = box_border
                ws.row_dimensions[row_cursor].height = 20
                row_cursor += 1

            row_cursor += 1

    if mode == "category":
        grouped: dict[str, list[dict[str, Any]]] = {}
        for m in model_rows:
            cname = (m.get("category_name") or "Uncategorized").strip()
            grouped.setdefault(cname, []).append(m)
        ordered_cats = (
            [c["category_name"] for c in (category_rows or []) if c.get("category_name") in grouped]
            if category_rows
            else list(grouped.keys())
        )
        for cname in grouped.keys():
            if cname not in ordered_cats:
                ordered_cats.append(cname)

        if not ordered_cats:
            _write_model_blocks([], show_cat=False)
        else:
            for cname in ordered_cats:
                c_models = grouped[cname]
                c_qty = sum(int(m.get("current_stock_qty") or 0) for m in c_models)
                c_sn = sum(int(m.get("available_count") or 0) for m in c_models)
                ws.cell(row=row_cursor, column=1, value="CAT").alignment = Alignment(horizontal="center", vertical="center")
                ws.cell(row=row_cursor, column=2, value=f"CATEGORY: {cname}").alignment = Alignment(horizontal="left", vertical="center")
                ws.merge_cells(start_row=row_cursor, start_column=2, end_row=row_cursor, end_column=3)
                ws.cell(row=row_cursor, column=4, value=f"Models: {len(c_models)}  |  Stock Qty: {c_qty}  |  Serials: {c_sn}").alignment = Alignment(horizontal="right", vertical="center")
                for c_i in range(1, 5):
                    c_obj = ws.cell(row=row_cursor, column=c_i)
                    c_obj.fill = fill_cat
                    c_obj.font = font_cat
                    c_obj.border = header_box
                ws.row_dimensions[row_cursor].height = 24
                row_cursor += 1
                _write_model_blocks(c_models, show_cat=False)
    else:
        _write_model_blocks(model_rows, show_cat=True)

    # Set comfortable column widths for Sheet 1
    ws.column_dimensions["A"].width = 10
    ws.column_dimensions["B"].width = 36
    ws.column_dimensions["C"].width = 36
    ws.column_dimensions["D"].width = 36
    for extra_col in ("E", "F", "G", "H"):
        if ws.column_dimensions[extra_col].width is None:
            ws.column_dimensions[extra_col].width = 16
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0

    # Sheet 2: Flat Summary table for quick spreadsheet filtering
    ws_sum = wb.create_sheet(title="Summary")
    if mode == "category" and category_rows is not None:
        s_headers = [
            "Category", "Total Models", "In-Stock Models", "Out-of-Stock Models",
            "Available Stock Qty", "Available Serials", "Dispatched", "Damaged",
            "Total Inward", "Unmatched Outward",
        ]
        s_rows = [
            [
                c.get("category_name"), c.get("total_models", 0), c.get("in_stock_models", 0),
                c.get("out_of_stock_models", 0), c.get("current_stock_qty", 0), c.get("available_count", 0),
                c.get("dispatched_count", 0), c.get("damaged_count", 0), c.get("total_received", 0),
                c.get("unmatched_dispatched_count", 0),
            ]
            for c in category_rows
        ]
    else:
        s_headers = [
            "Product Name", "Category", "Brand", "Model", "Stock Qty",
            "Available", "Dispatched", "Damaged", "Total Inward",
            "Unmatched Outward", "Status", "Available Serial Numbers",
        ]
        s_rows = [
            [
                m.get("name"), m.get("category_name"), m.get("brand"), m.get("model"),
                m.get("current_stock_qty", 0), m.get("available_count", 0), m.get("dispatched_count", 0),
                m.get("damaged_count", 0), m.get("total_received", 0), m.get("unmatched_dispatched_count", 0),
                m.get("reminder_label") or ("In stock" if (m.get("current_stock_qty") or 0) > 0 else "Out of stock"),
                ", ".join(m.get("available_serials") or []) or "-",
            ]
            for m in model_rows
        ]

    ws_sum.append(s_headers)
    for col_idx in range(1, len(s_headers) + 1):
        cell = ws_sum.cell(row=1, column=col_idx)
        cell.fill = fill_head
        cell.font = font_th
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = box_border
    ws_sum.row_dimensions[1].height = 24
    for r_idx, r_data in enumerate(s_rows, start=2):
        ws_sum.append([str(v) if v is not None else "" for v in r_data])
        ws_sum.row_dimensions[r_idx].height = 20
        for col_idx in range(1, len(s_headers) + 1):
            c_obj = ws_sum.cell(row=r_idx, column=col_idx)
            c_obj.font = font_td
            c_obj.border = box_border
    for col in ws_sum.columns:
        max_len = max((len(str(c.value or "")) for c in col), default=0)
        ws_sum.column_dimensions[get_column_letter(col[0].column)].width = min(max(max_len + 3, 12), 55)

    buf = io.BytesIO()
    wb.save(buf)
    del kept_streams
    return buf.getvalue()


class GeneralReportNumberedCanvas(canvas.Canvas):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_number(num_pages)
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)

    def draw_page_number(self, page_count):
        self.saveState()
        self.setFont("Helvetica", 7)
        self.setFillColor(colors.HexColor("#333333"))
        page_w, page_h = A4
        text = f"Global Agencies Godown Management  •  Page {self._pageNumber} of {page_count}"
        self.drawCentredString(page_w / 2.0, 14, text)
        self.restoreState()


def export_to_pdf(
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[Any]],
    col_widths: Optional[list[float]] = None,
) -> bytes:
    """
    Renders standard monochrome A4 Portrait PDF reports (595 x 842 pt) with company logo.
    Computes proportional column widths to ensure the table never exceeds page margins.
    """
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=28,
        rightMargin=28,
        topMargin=24,
        bottomMargin=24,
    )
    styles = getSampleStyleSheet()

    cell_style = ParagraphStyle(
        "TableCell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7,
        leading=8.5,
        textColor=colors.black,
    )
    head_style = ParagraphStyle(
        "TableHead",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=9,
        textColor=colors.black,
    )

    content_width = 538.0
    story = [
        _build_standard_pdf_header(title, subtitle, content_width=content_width),
        Spacer(1, 8),
    ]

    # Proportional column width distribution to guarantee true A4 width fit (538 pt)
    has_real_records = any(
        r and any(str(cell).strip() not in ("", "-", "None", "No records found matching criteria") for cell in r)
        for r in rows
    )

    if not col_widths and headers:
        col_weights = []
        for c_idx in range(len(headers)):
            h_text = headers[c_idx]
            max_len = max(len(h_text), 6)
            if has_real_records:
                for r in rows[:100]:
                    if c_idx < len(r):
                        max_len = max(max_len, len(str(r[c_idx] or "")))
            col_weights.append(min(max_len, 32))
        tot_weight = sum(col_weights) or 1.0
        col_widths = [(w / tot_weight) * content_width for w in col_weights]

    # Convert headers to Paragraphs
    table_data = [[Paragraph(xml_escape(h), head_style) for h in headers]]
    table_styles = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAEAEA")),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8F8F8")]),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#555555")),
        ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black),
    ]

    if not has_real_records:
        empty_msg = Paragraph('<font color="#444444"><i>No records found matching criteria</i></font>', cell_style)
        dummy_row = [empty_msg]
        for _ in range(len(headers) - 1):
            dummy_row.append(Paragraph("", cell_style))
        table_data.append(dummy_row)
        table_styles.append(("SPAN", (0, 1), (-1, 1)))
        table_styles.append(("ALIGN", (0, 1), (-1, 1), "CENTER"))
    else:
        for r in rows:
            row_items = []
            for c_idx in range(len(headers)):
                val = r[c_idx] if c_idx < len(r) and r[c_idx] is not None else ""
                row_items.append(Paragraph(xml_escape(str(val)), cell_style))
            table_data.append(row_items)

    t = Table(table_data, colWidths=col_widths, repeatRows=1, hAlign="LEFT")
    t.setStyle(TableStyle(table_styles))
    story.append(t)
    doc.build(story, canvasmaker=GeneralReportNumberedCanvas)
    return buf.getvalue()


def _pack_serials_html(serial_entries: list[str], start_index: int = 1) -> str:
    """Format serial numbers cleanly 1, 2, or 3 per line in fixed-width spacing for 10pt Courier."""
    numbered = [f"{i}.&nbsp;{xml_escape(s)}" for i, s in enumerate(serial_entries, start=start_index)]
    max_len = max((len(s.replace("&nbsp;", " ")) for s in numbered), default=0)
    if max_len <= 23:
        items_per_line = 3
        col_char_width = 27
    elif max_len <= 40:
        items_per_line = 2
        col_char_width = 42
    else:
        items_per_line = 1
        col_char_width = 82

    lines = []
    for k in range(0, len(numbered), items_per_line):
        chunk = numbered[k : k + items_per_line]
        parts = []
        for idx, item_str in enumerate(chunk):
            if idx == len(chunk) - 1:
                parts.append(item_str)
            else:
                pad = max(2, col_char_width - len(item_str.replace("&nbsp;", " ")))
                parts.append(item_str + ("&nbsp;" * pad))
        lines.append("".join(parts))
    return "<br/>".join(lines)


def export_stock_report_to_pdf(
    title: str,
    subtitle: str,
    mode: str,
    model_rows: list[dict[str, Any]],
    category_rows: Optional[list[dict[str, Any]]] = None,
    filter_desc: str = "All",
) -> bytes:
    """
    Renders a standard black-and-white A4 stock report with company logo and available serial numbers.
    - mode == 'model': Model-wise available stock table + available serial numbers under each model.
    - mode == 'category': Category summary table + category-by-category model & serial breakdown.
    """
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=28,
        rightMargin=28,
        topMargin=24,
        bottomMargin=24,
    )
    styles = getSampleStyleSheet()
    content_width = 538.0

    bold_75 = ParagraphStyle("SB75", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.5, leading=9.5, textColor=colors.black)
    bold_8 = ParagraphStyle("SB8", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=colors.black)
    norm_7 = ParagraphStyle("SN7", parent=styles["Normal"], fontName="Helvetica", fontSize=7, leading=9, textColor=colors.black)
    norm_75 = ParagraphStyle("SN75", parent=styles["Normal"], fontName="Helvetica", fontSize=7.5, leading=9.5, textColor=colors.black)
    courier_75 = ParagraphStyle("SC75", parent=styles["Normal"], fontName="Courier", fontSize=7.5, leading=10.5, textColor=colors.black)
    head_c = ParagraphStyle("SHC", parent=bold_75, alignment=1)
    cell_c = ParagraphStyle("SCC", parent=norm_7, alignment=1)

    story = [
        _build_standard_pdf_header(title, subtitle, content_width=content_width),
        Spacer(1, 6),
    ]

    tot_models = len(model_rows)
    tot_stock_qty = sum(int(m.get("current_stock_qty") or 0) for m in model_rows)
    tot_avail_sn = sum(int(m.get("available_count") or 0) for m in model_rows)
    tot_disp = sum(int(m.get("dispatched_count") or 0) for m in model_rows)
    tot_dam = sum(int(m.get("damaged_count") or 0) for m in model_rows)

    summary_cols = [
        Paragraph(f"<b>Filter:</b> {xml_escape(filter_desc)}", norm_75),
        Paragraph(f"<b>Models:</b> {tot_models}", norm_75),
        Paragraph(f"<b>Stock Qty:</b> {tot_stock_qty}", norm_75),
        Paragraph(f"<b>Avail Serials:</b> {tot_avail_sn}", norm_75),
        Paragraph(f"<b>Dispatched:</b> {tot_disp}", norm_75),
    ]
    summary_bar = Table([summary_cols], colWidths=[178, 85, 95, 95, 85], hAlign="LEFT")
    summary_bar.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F2F2F2")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#999999")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(summary_bar)
    story.append(Spacer(1, 8))

    if mode == "category" and category_rows is not None:
        story.append(Paragraph("<b>1. Category Stock Summary</b>", bold_8))
        story.append(Spacer(1, 3))

        cat_headers = [
            Paragraph("<b>#</b>", head_c),
            Paragraph("<b>Category</b>", bold_75),
            Paragraph("<b>Models</b>", head_c),
            Paragraph("<b>In Stock</b>", head_c),
            Paragraph("<b>Stock Qty</b>", head_c),
            Paragraph("<b>Avail SNs</b>", head_c),
            Paragraph("<b>Dispatched</b>", head_c),
            Paragraph("<b>Damaged</b>", head_c),
            Paragraph("<b>Total In</b>", head_c),
        ]
        cat_table_data = [cat_headers]
        if not category_rows:
            cat_table_data.append([Paragraph("<i>No categories found matching criteria</i>", norm_75)] + [""] * 8)
            cat_tbl = Table(cat_table_data, colWidths=[24, 154, 48, 48, 54, 54, 56, 48, 52], hAlign="LEFT")
            cat_tbl.setStyle(TableStyle([
                ("GRID", (0, 0), (-1, -1), 0.35, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAEAEA")),
                ("SPAN", (0, 1), (-1, 1)),
                ("ALIGN", (0, 1), (-1, 1), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            story.append(cat_tbl)
            doc.build(story, canvasmaker=GeneralReportNumberedCanvas)
            return buf.getvalue()

        for idx, c in enumerate(category_rows, start=1):
            cat_table_data.append([
                Paragraph(str(idx), cell_c),
                Paragraph(f"<b>{xml_escape(str(c.get('category_name') or '-'))}</b>", bold_75),
                Paragraph(str(c.get("total_models", 0)), cell_c),
                Paragraph(str(c.get("in_stock_models", 0)), cell_c),
                Paragraph(f"<b>{c.get('current_stock_qty', 0)}</b>", ParagraphStyle("SCCB", parent=cell_c, fontName="Helvetica-Bold")),
                Paragraph(str(c.get("available_count", 0)), cell_c),
                Paragraph(str(c.get("dispatched_count", 0)), cell_c),
                Paragraph(str(c.get("damaged_count", 0)), cell_c),
                Paragraph(str(c.get("total_received", 0)), cell_c),
            ])

        cat_table_data.append([
            "",
            Paragraph("<b>TOTAL</b>", bold_75),
            Paragraph(f"<b>{sum(int(c.get('total_models') or 0) for c in category_rows)}</b>", head_c),
            Paragraph(f"<b>{sum(int(c.get('in_stock_models') or 0) for c in category_rows)}</b>", head_c),
            Paragraph(f"<b>{sum(int(c.get('current_stock_qty') or 0) for c in category_rows)}</b>", head_c),
            Paragraph(f"<b>{sum(int(c.get('available_count') or 0) for c in category_rows)}</b>", head_c),
            Paragraph(f"<b>{sum(int(c.get('dispatched_count') or 0) for c in category_rows)}</b>", head_c),
            Paragraph(f"<b>{sum(int(c.get('damaged_count') or 0) for c in category_rows)}</b>", head_c),
            Paragraph(f"<b>{sum(int(c.get('total_received') or 0) for c in category_rows)}</b>", head_c),
        ])

        cat_tbl = Table(cat_table_data, colWidths=[24, 154, 48, 48, 54, 54, 56, 48, 52], repeatRows=1, hAlign="LEFT")
        cat_tbl.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#555555")),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.black),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAEAEA")),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#EFEFEF")),
            ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]))
        story.append(cat_tbl)
        story.append(Spacer(1, 10))
        story.append(Paragraph("<b>2. Category-Wise Models &amp; Available Serial Numbers</b>", bold_8))
        story.append(Spacer(1, 4))

    def _append_model_serial_blocks(
        rows_subset: list[dict[str, Any]],
        include_category_label: bool = True,
    ) -> None:
        if not rows_subset:
            empty_tbl = Table(
                [[Paragraph("<i>No stock items found matching criteria</i>", norm_75)]],
                colWidths=[content_width],
                hAlign="LEFT",
            )
            empty_tbl.setStyle(TableStyle([
                ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]))
            story.append(empty_tbl)
            return

        courier_serial = ParagraphStyle(
            "SC10",
            parent=styles["Normal"],
            fontName="Courier-Bold",
            fontSize=10,
            leading=14,
            textColor=colors.black,
        )
        right_meta_style = ParagraphStyle("MRMeta", parent=bold_75, alignment=2)

        for idx, m in enumerate(rows_subset, start=1):
            brand = (m.get("brand") or "").strip()
            model = (m.get("model") or "").strip()
            pname = (m.get("name") or "").strip()
            cat_name = (m.get("category_name") or "-").strip()
            sqty = int(m.get("current_stock_qty") or 0)
            serials = m.get("available_serials") or []

            model_label = f"{brand} - {model}".strip(" -") or pname or "Model"
            left_html = f"<b>{idx}. {xml_escape(model_label)}</b>"
            if pname and pname.lower() not in (
                model_label.lower(),
                f"{brand} {model}".strip().lower(),
                model.lower(),
            ):
                left_html += f" <font size=7 color='#333333'>({xml_escape(pname)})</font>"
            if include_category_label:
                left_html += f" &nbsp;<font size=7 color='#333333'>[{xml_escape(cat_name)}]</font>"

            right_html = f"Stock Qty: {sqty}  |  Serials: {len(serials)}"

            header_bar = Table(
                [[Paragraph(left_html, bold_8), Paragraph(right_html, right_meta_style)]],
                colWidths=[368, 170],
                hAlign="LEFT",
            )
            header_bar.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EAEAEA")),
                ("BOX", (0, 0), (-1, -1), 0.6, colors.black),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]))

            serial_rows: list[list[Any]] = []
            if serials:
                chunk_size = 24
                for offset in range(0, len(serials), chunk_size):
                    chunk = serials[offset : offset + chunk_size]
                    packed_html = _pack_serials_html(chunk, start_index=offset + 1)
                    serial_rows.append([Paragraph(packed_html, courier_serial)])
            else:
                serial_rows.append([
                    Paragraph(
                        f"<font color='#444444'><i>No scanned serial numbers in stock (Stock Qty: {sqty})</i></font>",
                        norm_75,
                    )
                ])

            serial_box = Table(serial_rows, colWidths=[content_width], hAlign="LEFT")
            serial_box.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]))

            story.append(header_bar)
            story.append(serial_box)
            story.append(Spacer(1, 6))

    if mode == "category":
        if not model_rows:
            _append_model_serial_blocks([], include_category_label=False)
        else:
            grouped: dict[str, list[dict[str, Any]]] = {}
            for m in model_rows:
                cname = (m.get("category_name") or "Uncategorized").strip()
                grouped.setdefault(cname, []).append(m)

            ordered_cats = (
                [c["category_name"] for c in (category_rows or []) if c.get("category_name") in grouped]
                if category_rows
                else list(grouped.keys())
            )
            for cname in grouped.keys():
                if cname not in ordered_cats:
                    ordered_cats.append(cname)

            for cname in ordered_cats:
                c_models = grouped[cname]
                c_qty = sum(int(m.get("current_stock_qty") or 0) for m in c_models)
                c_sn = sum(int(m.get("available_count") or 0) for m in c_models)
                cat_bar = Table(
                    [[
                        Paragraph(f"<b>CATEGORY: {xml_escape(cname)}</b>", bold_8),
                        Paragraph(
                            f"<b>Models: {len(c_models)}  |  Stock Qty: {c_qty}  |  Avail Serials: {c_sn}</b>",
                            ParagraphStyle("CBR", parent=bold_75, alignment=2),
                        ),
                    ]],
                    colWidths=[288, 250],
                    hAlign="LEFT",
                )
                cat_bar.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#DCDCDC")),
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.black),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ]))
                story.append(cat_bar)
                story.append(Spacer(1, 3))
                _append_model_serial_blocks(c_models, include_category_label=False)
                story.append(Spacer(1, 6))
    else:
        _append_model_serial_blocks(model_rows, include_category_label=True)

    story.append(Spacer(1, 10))
    sign_tbl = Table(
        [[
            Paragraph(
                f"<b>Summary:</b> {tot_models} Model(s), Stock Qty: {tot_stock_qty}, Available Serials: {tot_avail_sn}.",
                norm_75,
            ),
            Paragraph("Verified By / Signature: ___________________________", ParagraphStyle("SIGR", parent=norm_75, alignment=2)),
        ]],
        colWidths=[288, 250],
        hAlign="LEFT",
    )
    story.append(sign_tbl)
    doc.build(story, canvasmaker=GeneralReportNumberedCanvas)
    return buf.getvalue()


class InwardRegisterNumberedCanvas(canvas.Canvas):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_number(num_pages)
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)

    def draw_page_number(self, page_count):
        self.saveState()
        self.setFont("Helvetica", 7)
        self.setFillColor(colors.HexColor("#64748B"))
        page_w, page_h = A4
        text = f"Global Agencies Godown Management  •  Inward Serial Register  •  Page {self._pageNumber} of {page_count}"
        self.drawCentredString(page_w / 2.0, 14, text)
        self.restoreState()


def export_inward_register_to_pdf(
    title: str,
    subtitle: str,
    filter_desc: str,
    model_groups: list[dict[str, Any]],
    totals: dict[str, int],
) -> bytes:
    """
    Renders official Today Inward Serial Register grouped cleanly by model for A4 portrait print.
    Designed with compact margins and proportions so everyday inward operations fit on a single A4 sheet.
    """
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=28,
        rightMargin=28,
        topMargin=26,
        bottomMargin=26,
    )
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        "RegTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=13,
        leading=15,
        textColor=colors.HexColor("#1E1B4B"),
    )
    sub_style = ParagraphStyle(
        "RegSub",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=10,
        textColor=colors.HexColor("#64748B"),
    )
    model_bar_left = ParagraphStyle(
        "ModelBarLeft",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=colors.white,
    )
    model_bar_right = ParagraphStyle(
        "ModelBarRight",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=11,
        textColor=colors.HexColor("#FEF08A"),
        alignment=2,
    )
    head_style = ParagraphStyle(
        "RegTh",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=9,
        textColor=colors.HexColor("#334155"),
        alignment=0,
    )
    cell_style = ParagraphStyle(
        "RegTd",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7,
        leading=8.5,
        textColor=colors.HexColor("#0F172A"),
    )
    serial_cell = ParagraphStyle(
        "RegSn",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=9,
        textColor=colors.HexColor("#1E1B4B"),
    )
    badge_stock_in = ParagraphStyle(
        "BadgeIn",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7,
        leading=8.5,
        textColor=colors.HexColor("#047857"),
    )
    badge_return = ParagraphStyle(
        "BadgeRet",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7,
        leading=8.5,
        textColor=colors.HexColor("#4338CA"),
    )
    badge_damaged = ParagraphStyle(
        "BadgeDam",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7,
        leading=8.5,
        textColor=colors.HexColor("#B91C1C"),
    )

    story = []

    # 1. Header Banner
    story.append(Paragraph(title, title_style))
    story.append(Spacer(1, 2))
    gen_time = format_ist_datetime(now_ist())
    meta_line = f"{subtitle}  •  Generated: {gen_time}"
    story.append(Paragraph(meta_line, sub_style))
    story.append(Spacer(1, 5))

    # 2. Stats summary bar (total width = 538 pt)
    total_models = totals.get("total_models", 0)
    total_serials = totals.get("total_serials", 0)
    stock_in = totals.get("stock_in", 0)
    returns = totals.get("returns", 0)
    damaged = totals.get("damaged", 0)

    summary_data = [
        [
            Paragraph(f"<b>Filter:</b> {filter_desc}", cell_style),
            Paragraph(f"<b>Models:</b> {total_models}", cell_style),
            Paragraph(f"<b>Total:</b> <font color='#3C3489'><b>{total_serials}</b></font>", cell_style),
            Paragraph(f"<b>Stock In:</b> <font color='#059669'><b>{stock_in}</b></font>", cell_style),
            Paragraph(f"<b>Returns:</b> <font color='#4338CA'><b>{returns}</b></font>", cell_style),
            Paragraph(f"<b>Damaged:</b> <font color='#DC2626'><b>{damaged}</b></font>", cell_style),
        ]
    ]
    summary_table = Table(summary_data, colWidths=[148, 78, 78, 78, 78, 78])
    summary_table.setStyle(
        TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F1F5F9")),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ])
    )
    story.append(summary_table)
    story.append(Spacer(1, 6))

    if not model_groups:
        no_rec = ParagraphStyle("NoRec", parent=styles["Normal"], fontName="Helvetica", fontSize=9, textColor=colors.HexColor("#64748B"), alignment=1)
        story.append(Spacer(1, 30))
        story.append(Paragraph("No inward serial numbers found matching criteria for today.", no_rec))
        doc.build(story, canvasmaker=InwardRegisterNumberedCanvas)
        return buf.getvalue()

    # Column widths total = 538 pt (matches A4 printable width)
    col_widths = [24, 145, 52, 67, 95, 55, 100]

    for grp in model_groups:
        brand = grp.get("brand") or "Unknown"
        model = grp.get("model") or "Model"
        pname = grp.get("product_name") or ""
        cat = grp.get("category") or ""
        serials = grp.get("serials") or []
        count = len(serials)

        # Model Header Bar (538 pt)
        left_txt = f"{brand.upper()} &nbsp;•&nbsp; <b>{model}</b> &nbsp; <font color='#E0E7FF' size=7.5>({pname}) &nbsp;[{cat}]</font>"
        right_txt = f"TOTAL: {count} UNIT{'S' if count != 1 else ''}"
        model_bar = Table(
            [[Paragraph(left_txt, model_bar_left), Paragraph(right_txt, model_bar_right)]],
            colWidths=[418, 120],
        )
        model_bar.setStyle(
            TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#3C3489")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 2.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ])
        )

        # Serials Table (using plain string cells with TableStyle for high-performance rendering of 25,000+ serials)
        table_rows = [
            ["#", "Serial Number", "Unit", "Inward Type", "Invoice / DC Ref", "Time", "Received By"]
        ]

        t_style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E2E8F0")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 7.5),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#334155")),
            ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
            ("FONTSIZE", (0, 1), (-1, -1), 7),
            ("TEXTCOLOR", (0, 1), (-1, -1), colors.HexColor("#0F172A")),
            ("FONTNAME", (1, 1), (1, -1), "Helvetica-Bold"),
            ("TEXTCOLOR", (1, 1), (1, -1), colors.HexColor("#1E1B4B")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
        ]

        for idx, s in enumerate(serials, start=1):
            itype = s.get("inward_type", "Stock In")
            u_val = s.get("unit_type")
            u_disp = u_val.capitalize() if (u_val and str(u_val).strip().lower() in ("indoor", "outdoor")) else "-"
            table_rows.append([
                str(idx),
                s.get("serial_number", "-"),
                u_disp,
                itype,
                s.get("reference") or "-",
                s.get("time") or "-",
                s.get("received_by") or "-",
            ])

        serials_table = Table(table_rows, colWidths=col_widths, repeatRows=1)
        serials_table.setStyle(TableStyle(t_style))

        story.append(model_bar)
        story.append(serials_table)
        story.append(Spacer(1, 6))

    # Verification / Sign-off Footer (538 pt)
    sign_data = [
        [
            Paragraph(f"<b>Report Summary:</b> {total_serials} Total Serial(s) across {total_models} Model(s).", cell_style),
            Paragraph("Godown Inward Verifier Signature: ___________________________", cell_style),
        ]
    ]
    sign_table = Table(sign_data, colWidths=[288, 250])
    sign_table.setStyle(
        TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ])
    )
    story.append(Spacer(1, 4))
    story.append(sign_table)

    doc.build(story, canvasmaker=InwardRegisterNumberedCanvas)
    return buf.getvalue()



class BillNumberedCanvas(canvas.Canvas):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_number(num_pages)
            canvas.Canvas.showPage(self)
        canvas.Canvas.save(self)

    def draw_page_number(self, page_count):
        self.saveState()
        self.setFont("Helvetica", 7)
        self.setFillColor(colors.HexColor("#334155"))
        page_w, page_h = A4
        bill_num = getattr(self, "_bill_number", "")
        text = f"This is a Computer Generated Delivery Challan | Bill #{bill_num} | Page {self._pageNumber} of {page_count}"
        self.drawCentredString(page_w / 2.0, 15, text)
        self.restoreState()


def export_bill_to_pdf(bill: dict[str, Any]) -> bytes:
    """
    Renders the official Delivery Challan PDF matching frontend/src/utils/generateBillPdf.ts
    using the jsPDF generator script. Falls back to ReportLab if Node.js is unavailable.
    """
    import json
    import subprocess
    import tempfile

    script_path = os.path.join(os.path.dirname(__file__), "generate_bill_pdf.js")
    if os.path.exists(script_path):
        in_path = None
        out_path = None
        try:
            with tempfile.NamedTemporaryFile("w+", suffix=".json", delete=False, encoding="utf-8") as in_f:
                json.dump(bill, in_f)
                in_path = in_f.name

            with tempfile.NamedTemporaryFile("r+", suffix=".pdf", delete=False) as out_f:
                out_path = out_f.name

            cmd = ["node", script_path, in_path, out_path]
            proc = subprocess.run(cmd, capture_output=True, timeout=15)
            if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                with open(out_path, "rb") as f:
                    pdf_data = f.read()
                try:
                    os.unlink(in_path)
                    os.unlink(out_path)
                except Exception:
                    pass
                return pdf_data
        except Exception:
            pass
        finally:
            for p in (in_path, out_path):
                if p and os.path.exists(p):
                    try:
                        os.unlink(p)
                    except Exception:
                        pass

    # Fallback to ReportLab implementation below
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=34,
        rightMargin=34,
        topMargin=30,
        bottomMargin=30,
    )

    styles = getSampleStyleSheet()
    content_width = 527.0  # 595.27 - 68

    title_style = ParagraphStyle(
        "TallyTitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=14,
        alignment=1,
        textColor=colors.black,
    )
    sub_title_style = ParagraphStyle(
        "TallySubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=9.5,
        alignment=1,
        textColor=colors.black,
    )
    bold_7 = ParagraphStyle("B7", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7, leading=8.5, textColor=colors.black)
    bold_8 = ParagraphStyle("B8", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=colors.black)
    bold_9 = ParagraphStyle("B9", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=9, leading=11, textColor=colors.black)
    norm_7 = ParagraphStyle("N7", parent=styles["Normal"], fontName="Helvetica", fontSize=7.2, leading=9, textColor=colors.black)
    norm_75 = ParagraphStyle("N75", parent=styles["Normal"], fontName="Helvetica", fontSize=7.5, leading=9.5, textColor=colors.black)
    norm_8 = ParagraphStyle("N8", parent=styles["Normal"], fontName="Helvetica", fontSize=8, leading=10, textColor=colors.black)
    courier_8 = ParagraphStyle("C8", parent=styles["Normal"], fontName="Courier", fontSize=8, leading=11.5, textColor=colors.black)

    story = []

    # 1. TOP HEADER BOX
    shop_name = bill.get("shop_name", "UNKNOWN SHOP")
    shop_city = bill.get("shop_city") or ""
    remarks = bill.get("remarks") or ""
    dest_str = f"Location: {shop_city}" if shop_city else ""
    rem_str = f"Remarks: {remarks}" if remarks else ""

    # Optional Logo
    logo_widget = None
    assets_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets")
    logo_file = os.path.join(assets_dir, "logo.png")
    if not os.path.exists(logo_file):
        logo_file = os.path.join("a:/GA STOCK/mobile/assets/images/logo.png")
    if os.path.exists(logo_file):
        try:
            logo_widget = Image(logo_file, width=28, height=28)
        except Exception:
            logo_widget = None

    if logo_widget:
        consignor_text = [
            Paragraph("<b>GLOBAL LOGISTICS</b>", ParagraphStyle("GL", parent=bold_9, fontSize=10, leading=12)),
            Paragraph("Central Warehouse & Distribution", norm_7),
            Paragraph("Stock Management & Automated Serial Register", norm_7),
        ]
        consignor_row = Table([[logo_widget, consignor_text]], colWidths=[34, 236])
        consignor_row.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        left_consignor = [
            Paragraph("<b>Consignor / Dispatcher:</b>", bold_7),
            Spacer(1, 2),
            consignor_row,
        ]
    else:
        left_consignor = [
            Paragraph("<b>Consignor / Dispatcher:</b>", bold_7),
            Spacer(1, 2),
            Paragraph("<b>GLOBAL LOGISTICS</b>", ParagraphStyle("GL", parent=bold_9, fontSize=10.5, leading=12.5)),
            Paragraph("Central Warehouse & Distribution", norm_7),
            Paragraph("Stock Management & Automated Serial Register", norm_7),
        ]

    left_consignee = [
        Paragraph("<b>Consignee / Buyer (Dispatch To):</b>", bold_7),
        Spacer(1, 2),
        Paragraph(f"<b>{shop_name}</b>", bold_9),
    ]
    if bill.get("shop_gstin"):
        left_consignee.append(Paragraph(f"<b>GSTIN / UIN:</b> {bill['shop_gstin'].strip()}", norm_7))
    if bill.get("shop_address"):
        left_consignee.append(Paragraph(f"Address: {bill['shop_address'].strip()}", norm_7))
    loc_parts = []
    if bill.get("shop_city"):
        loc_parts.append(bill["shop_city"].strip())
    if bill.get("shop_state"):
        loc_parts.append(f"State: {bill['shop_state'].strip()}")
    if bill.get("shop_pincode"):
        loc_parts.append(f"PIN: {bill['shop_pincode'].strip()}")
    if loc_parts:
        left_consignee.append(Paragraph(f"Location: {', '.join(loc_parts)}", norm_7))
    contact_parts = []
    if bill.get("shop_phone"):
        contact_parts.append(f"Ph: {bill['shop_phone'].strip()}")
    if bill.get("shop_contact_person"):
        contact_parts.append(f"Attn: {bill['shop_contact_person'].strip()}")
    if contact_parts:
        left_consignee.append(Paragraph(" • ".join(contact_parts), norm_7))
    if rem_str:
        left_consignee.append(Paragraph(rem_str, norm_7))

    left_table = Table([[left_consignor], [left_consignee]], colWidths=[280])
    left_table.setStyle(TableStyle([
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.black),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))

    bill_num = bill.get("bill_number", "-")
    txn_date = bill.get("transaction_date", "-")
    disp_name = bill.get("dispatched_by_name") or bill.get("dispatcher_name") or "-"
    raw_ref = (bill.get("delivery_reference") or "").strip()
    is_ref_bill_no = raw_ref.lower() == str(bill_num).strip().lower() or raw_ref.lower().startswith("tally:")
    veh_val = bill.get("vehicle_number") or (raw_ref if not is_ref_bill_no and raw_ref else None) or "Direct / Local"
    destination = bill.get("destination") or (shop_city if shop_city else shop_name)

    right_meta = [
        Paragraph(f"Challan / Bill No.:  <b>{bill_num}</b>", norm_75),
        Spacer(1, 2),
        Paragraph(f"Dated:  <b>{txn_date}</b>", norm_75),
        Spacer(1, 2),
        Paragraph(f"Dispatched By:  <b>{disp_name}</b>", norm_75),
        Spacer(1, 2),
        Paragraph(f"Vehicle / Reg No.:  <b>{veh_val}</b>", norm_75),
        Spacer(1, 2),
    ]
    if bill.get("transporter_name"):
        right_meta.extend([
            Paragraph(f"Transporter:  {bill['transporter_name'].strip()}", norm_75),
            Spacer(1, 2),
        ])
    if bill.get("delivery_note"):
        right_meta.extend([
            Paragraph(f"Delivery Note:  {bill['delivery_note'].strip()}", norm_75),
            Spacer(1, 2),
        ])
    right_meta.extend([
        Paragraph("Mode of Transport:  Road / Local Delivery", norm_75),
        Spacer(1, 2),
        Paragraph(f"Destination:  {destination}", norm_75),
    ])

    title_block = [
        Paragraph("DELIVERY CHALLAN", title_style),
        Spacer(1, 2),
        Paragraph("(CENTRAL WAREHOUSE OUTWARD DISPATCH / STOCK TRANSFER VOUCHER)", sub_title_style),
        Spacer(1, 3),
    ]

    header_table = Table([
        [Table([[title_block]], colWidths=[content_width])],
        [Table([[left_table, right_meta]], colWidths=[285, 242])],
    ], colWidths=[content_width])

    header_table.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.25, colors.black),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.black),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story.append(header_table)
    story.append(Spacer(1, 8))

    # 2. TABLE 1: DESCRIPTION OF GOODS DISPATCHED
    story.append(Paragraph("<b>1. Description of Goods Dispatched</b>", bold_9))
    story.append(Spacer(1, 3))

    batches = bill.get("batches", [])
    model_head = [
        Paragraph("<b>SI No.</b>", ParagraphStyle("THC", parent=bold_8, alignment=1)),
        Paragraph("<b>Brand</b>", bold_8),
        Paragraph("<b>Model</b>", bold_8),
        Paragraph("<b>Description / Specification</b>", bold_8),
        Paragraph("<b>Quantity</b>", ParagraphStyle("THR", parent=bold_8, alignment=2)),
    ]
    model_rows = [model_head]
    total_qty = 0

    for idx, b in enumerate(batches, start=1):
        brand = b.get("brand") if isinstance(b, dict) else getattr(b, "brand", "-")
        model = b.get("model") if isinstance(b, dict) else getattr(b, "model", "-")
        p_name = b.get("product_name") if isinstance(b, dict) else getattr(b, "product_name", "-")
        qty = b.get("quantity") if isinstance(b, dict) else getattr(b, "quantity", 0)
        total_qty += qty

        model_rows.append([
            Paragraph(str(idx), ParagraphStyle("MC", parent=norm_8, alignment=1)),
            Paragraph(f"<b>{brand}</b>", bold_8),
            Paragraph(f"<b>{model}</b>", bold_8),
            Paragraph(str(p_name or "-"), norm_8),
            Paragraph(f"<b>{qty} Units</b>", ParagraphStyle("MR", parent=bold_8, alignment=2)),
        ])

    # Total row
    model_rows.append([
        "",
        Paragraph("<b>TOTAL</b>", bold_8),
        Paragraph(f"<b>{len(batches)} Model(s)</b>", bold_8),
        "",
        Paragraph(f"<b>{total_qty} Units</b>", ParagraphStyle("TR", parent=bold_8, alignment=2)),
    ])

    m_table = Table(model_rows, colWidths=[38, 90, 120, 189, 90], repeatRows=1)
    m_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.25, colors.black),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F2F2F2")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#F2F2F2")),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(m_table)
    story.append(Spacer(1, 10))

    # 3. TABLE 2: SERIAL NUMBER REGISTER (GROUPED BY MODEL & 3 PER LINE)
    story.append(Paragraph("<b>2. Serial Number Register</b>", bold_9))
    story.append(Spacer(1, 3))

    serial_table_data = [
        [
            Paragraph("<b>Model Details & Serial Number Register</b>", bold_8),
            Paragraph("<b>Quantity</b>", ParagraphStyle("SHR", parent=bold_8, alignment=2)),
        ]
    ]

    for b_idx, b in enumerate(batches, start=1):
        brand = b.get("brand") if isinstance(b, dict) else getattr(b, "brand", "-")
        model = b.get("model") if isinstance(b, dict) else getattr(b, "model", "-")
        p_name = b.get("product_name") if isinstance(b, dict) else getattr(b, "product_name", "")
        desc_text = f"  |  {p_name}" if (p_name and p_name != f"{brand} {model}") else ""
        qty = b.get("quantity") if isinstance(b, dict) else getattr(b, "quantity", 0)
        lines = b.get("lines", []) if isinstance(b, dict) else getattr(b, "lines", [])

        # Model header subrow
        serial_table_data.append([
            Paragraph(f"<b>{b_idx}.  {brand} - {model}{desc_text}</b>", bold_8),
            Paragraph(f"<b>{qty} {'Unit' if qty == 1 else 'Units'}</b>", ParagraphStyle("SHR2", parent=bold_8, alignment=2)),
        ])

        # Serial numbers packed 3 per line
        if not lines:
            serial_table_data.append([
                Paragraph("<i>No scanned serial numbers recorded for this batch</i>", norm_75),
                "",
            ])
        else:
            serial_entries = []
            for l_idx, l in enumerate(lines, start=1):
                s_text = l.get("serial_text") if isinstance(l, dict) else getattr(l, "serial_text", "-")
                u_type = l.get("unit_type") if isinstance(l, dict) else getattr(l, "unit_type", None)
                is_dual = u_type and str(u_type).strip().lower() in ("indoor", "outdoor", "idu", "odu")
                u_tag = f" [{str(u_type).strip().upper()}]" if is_dual else ""
                serial_entries.append(f"{l_idx}.&nbsp;{s_text}{u_tag}")

            max_len = max((len(s.replace("&nbsp;", " ")) for s in serial_entries), default=0)
            items_per_line = 2 if max_len > 28 else 3
            col_width = 52 if items_per_line == 2 else 34

            formatted_lines = []
            for k in range(0, len(serial_entries), items_per_line):
                chunk = serial_entries[k:k+items_per_line]
                row_parts = []
                for c_idx, item_str in enumerate(chunk):
                    if c_idx == len(chunk) - 1:
                        row_parts.append(item_str)
                    else:
                        pad_len = max(2, col_width - len(item_str.replace("&nbsp;", " ")))
                        row_parts.append(item_str + ("&nbsp;" * pad_len))
                formatted_lines.append("".join(row_parts))

            body_html = "<br/>".join(formatted_lines)
            serial_table_data.append([
                Paragraph(body_html, courier_8),
                "",
            ])

    s_table = Table(serial_table_data, colWidths=[437, 90], repeatRows=1)
    s_table_style = [
        ("GRID", (0, 0), (-1, -1), 0.25, colors.black),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F2F2F2")),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]

    row_cursor = 1
    for b in batches:
        # Model row
        s_table_style.append(("BACKGROUND", (0, row_cursor), (-1, row_cursor), colors.HexColor("#F2F2F2")))
        row_cursor += 1
        # Serial body row (span 2 columns)
        s_table_style.append(("SPAN", (0, row_cursor), (1, row_cursor)))
        s_table_style.append(("TOPPADDING", (0, row_cursor), (1, row_cursor), 5))
        s_table_style.append(("BOTTOMPADDING", (0, row_cursor), (1, row_cursor), 6))
        row_cursor += 1

    s_table.setStyle(TableStyle(s_table_style))
    story.append(s_table)
    story.append(Spacer(1, 10))

    # 4. DECLARATION & SIGNATURE FOOTER BOX
    left_sign = [
        Paragraph("<b>Declaration:</b>", bold_7),
        Spacer(1, 2),
        Paragraph(
            "We declare that this Delivery Challan shows the actual quantity of goods dispatched and all serial numbers listed have been physically scanned and verified prior to warehouse release.",
            norm_7,
        ),
        Spacer(1, 14),
        Paragraph("<b>Customer / Receiver's Signature & Seal</b>", bold_7),
    ]

    right_sign = [
        Paragraph("<b>for GLOBAL LOGISTICS</b>", bold_8),
        Paragraph("(Central Warehouse Dispatch Authority)", norm_7),
        Spacer(1, 18),
        Paragraph("<b>Authorised Signatory</b>", ParagraphStyle("AS", parent=bold_7, alignment=2)),
    ]

    sign_table = Table([[left_sign, right_sign]], colWidths=[310, 217])
    sign_table.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.25, colors.black),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.black),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    story.append(KeepTogether([sign_table]))

    def set_canvas_bill(canvas_obj, doc_obj):
        canvas_obj._bill_number = bill_num

    doc.build(story, canvasmaker=BillNumberedCanvas, onFirstPage=set_canvas_bill, onLaterPages=set_canvas_bill)
    return buf.getvalue()