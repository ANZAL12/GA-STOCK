"""
=============================================================================
CRITICAL ARCHITECTURAL INVARIANT: TALLY IS STRICTLY READ-ONLY
-----------------------------------------------------------------------------
Under NO circumstances does this system write, alter, create, import, or
modify any records in Tally Prime.
- All requests sent to Tally use `<TALLYREQUEST>Export</TALLYREQUEST>` or
  `<TALLYREQUEST>Export Data</TALLYREQUEST>`.
- No `<TALLYREQUEST>Import</TALLYREQUEST>` or `<ACTION>ALTER/CREATE</ACTION>`
  payloads are ever sent.
- All data flow is one-way: TALLY -> GODOWN MANAGEMENT SYSTEM (READ ONLY).
=============================================================================
"""
import asyncio
import functools
import json
import logging
import os
import re
import secrets
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy import delete, distinct, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.config import settings
from app.core.websocket_manager import ws_manager
from app.models.audit import AuditLog
from app.models.category import Category
from app.models.inward import InwardBatch
from app.models.outward import OutwardBatch, OutwardLine
from app.models.product import Product
from app.models.return_ import Return
from app.models.serial import SerialNumber
from app.models.shop import Shop
from app.models.tally import (
    TallyConfig,
    TallySalesVoucher,
    TallySyncHistory,
    TallyVoucherItem,
)

logger = logging.getLogger("tally_service")
if not logger.handlers:
    _tally_handler = logging.StreamHandler()
    _tally_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger.addHandler(_tally_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


# ---------------------------------------------------------------------------
# XML Helper Utilities
# ---------------------------------------------------------------------------

def escape_xml(text: Optional[str]) -> str:
    if not text:
        return ""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


_ILLEGAL_XML_ENTITY_RE = re.compile(r'&#(?:[0-8]|1[1-2]|1[4-9]|[2-3][0-9]);')
_CONTROL_CHAR_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
_XMLNS_RE = re.compile(r'xmlns:([A-Za-z_][\w.-]*)\s*=')
_PREFIX_TAG_RE = re.compile(r'<(/?)([A-Za-z_][\w.-]*):(?=[A-Za-z_])')
_KNOWN_UNBOUND_PREFIX_RE = re.compile(r'<(/?)(?:UDF|RC|VCH|STK):(?=[A-Za-z_])', re.IGNORECASE)


def sanitize_tally_xml(xml_content: str) -> str:
    """
    Sanitizes Tally XML by stripping illegal XML character entity references
    (like &#4; in CSTFORMISSUETYPE), unprintable control characters, and
    undeclared XML namespace prefixes (like <UDF:...> emitted by TallyPrime
    without xmlns:UDF) that cause standard XML parsers to fail.
    Optimized with fast substring early-exits to avoid scanning clean strings.
    """
    if not xml_content:
        return ""

    s = xml_content
    # 1. Fast guard: entity references (rare in clean XML)
    if "&#" in s:
        s = _ILLEGAL_XML_ENTITY_RE.sub('', s)

    # 2. Fast guard: control characters
    if _CONTROL_CHAR_RE.search(s):
        s = _CONTROL_CHAR_RE.sub('', s)

    # 3. Fast guard: undeclared namespace prefix
    if ":" in s:
        if "xmlns:" in s:
            declared_ns = set(_XMLNS_RE.findall(s))
            declared_ns.add("xml")

            def _strip_unbound_prefix(match: re.Match) -> str:
                slash, prefix = match.group(1), match.group(2)
                if prefix in declared_ns:
                    return match.group(0)
                return f"<{slash}"

            s = _PREFIX_TAG_RE.sub(_strip_unbound_prefix, s)
        else:
            s = _KNOWN_UNBOUND_PREFIX_RE.sub(r'<\1', s)

    return s


def clean_xml_text(elem: Optional[ET.Element]) -> str:
    if elem is None or elem.text is None:
        return ""
    return elem.text.strip()


GSTIN_REGEX = re.compile(r"\b([0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1})\b", re.IGNORECASE)


def extract_gstin(text: Optional[str]) -> Optional[str]:
    """Extract and validate 15-character Indian GSTIN from string."""
    if not text:
        return None
    cleaned = text.strip().replace("-", "").replace(" ", "").upper()
    match = GSTIN_REGEX.search(cleaned)
    if match:
        return match.group(1).upper()
    match_raw = GSTIN_REGEX.search(text.strip())
    if match_raw:
        return match_raw.group(1).upper()
    return None


def extract_gstin_from_element(elem: Optional[ET.Element]) -> Optional[str]:
    """
    Searches an XML element (Ledger or Voucher header) for GSTIN.
    Checks priority tags and nested mailing/statutory lists.
    Avoids expensive recursive scans into inventory lines.
    """
    if elem is None:
        return None

    # 1. Direct priority tags
    PRIORITY_TAGS = (
        "PARTYGSTIN",
        "GSTIN",
        "BUYERGSTIN",
        "CONSIGNEEGSTIN",
        "COUNTRYGSTIN",
        "GSTREGISTRATIONNUMBER",
        "LEDGERGSTIN",
        "PARTYREGISTRATIONNUMBER",
    )
    for tag in PRIORITY_TAGS:
        val = clean_xml_text(elem.find(tag))
        if val:
            g = extract_gstin(val)
            if g:
                return g

    # 2. Check nested lists (TallyPrime 3/4/5 puts it in LEDGSTREGDETAILS.LIST)
    for list_tag in ("LEDGSTREGDETAILS.LIST", "MAILINGDETAILS.LIST", "LEDGERENTRIES.LIST"):
        nested = elem.find(list_tag)
        if nested is not None:
            for child in nested.iter():
                txt = clean_xml_text(child)
                if txt:
                    g = extract_gstin(txt)
                    if g:
                        return g

    return None


def get_shop_root_name(name: str) -> str:
    """
    Normalizes shop name by removing brand suffixes/prefixes, e.g.:
    'UNIVERSAL AGENCIES - DAIKIN' -> 'UNIVERSAL AGENCIES'
    'UNIVERSAL AGENCIES (VOLTAS)' -> 'UNIVERSAL AGENCIES'
    'UNIVERSAL AGENCIES [LG]' -> 'UNIVERSAL AGENCIES'
    'UNIVERSAL AGENCIES - AC DIVISION' -> 'UNIVERSAL AGENCIES'
    'ABC ELECTRONICS DAIKIN' -> 'ABC ELECTRONICS'
    """
    if not name:
        return ""
    s = name.strip()

    # 1. Strip trailing parentheses or brackets
    s = re.sub(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]\s*$", "", s).strip()

    # 2. Strip trailing dash/slash brand identifiers
    s = re.sub(
        r"\s*[-–/:]\s*(daikin|voltas|lg|samsung|carrier|panasonic|hitachi|blue\s*star|mitsubishi|lloyd|godrej|haier|whirlpool|general|o\s*general|brand|division|distributor|dealer|sales|ac|service|branch|retail|wholesale|c&f).*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()

    # 3. Strip trailing plain brand words if there are multiple words
    words = s.split()
    if len(words) > 2:
        s = re.sub(
            r"\s+(daikin|voltas|lg|samsung|carrier|panasonic|hitachi|blue\s*star|mitsubishi|lloyd|godrej|haier|whirlpool|general|o\s*general|ac|division)$",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()

    # 4. Clean multiple spaces
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) >= 3 else name.strip()


def parse_tally_quantity(qty_str: Optional[str]) -> Tuple[float, Optional[str]]:
    """
    Parses Tally quantity strings like:
      ' 10 NOS' -> (10.0, 'NOS')
      ' 1,200 NOS' -> (1200.0, 'NOS')
      '-5 SET' -> (-5.0, 'SET')
      ' 100.50 KGS' -> (100.5, 'KGS')
      '12' -> (12.0, None)
    """
    if not qty_str:
        return 0.0, None
    s = str(qty_str).replace(",", "").strip()
    match = re.search(r"^(-?[\d\.]+)\s*([A-Za-z0-9]+)?", s)
    if match:
        try:
            val = float(match.group(1))
            uom = match.group(2) if match.group(2) else None
            return val, uom
        except ValueError:
            pass
    return 0.0, None


KNOWN_TALLY_BRANDS = (
    "CARRIER", "MIDEA", "O GENERAL", "GENERAL", "FUJITSU", "FORMENTY", "FMTY",
    "ROCKWELL", "CELFROST", "HAIER", "MITSUBISHI", "AMSTRAD", "WHIRLPOOL",
    "GODREJ", "GOGREJ", "BOSCH", "LLOYD", "IFB", "SAMSUNG", "LG", "DAIKIN", "VOLTAS",
    "BLUE STAR", "BLUESTAR", "PANASONIC", "HITACHI", "ZAROOKY",
)


def extract_clean_brand_and_model(item_name: str, parent_group: Optional[str] = None) -> Tuple[str, str]:
    """
    Extracts the true clean brand and model code from a Tally stock item name.
    Eliminates category prefixes ('AC ', 'WM ', 'REF ', 'LED ', 'W/M ') and
    redundant brand repetitions (e.g. 'CARRIER CARRIER AC 12K...').
    """
    if not item_name:
        return "General", ""

    raw_name = item_name.strip()

    # 1. Detect Brand
    brand = None
    for b in KNOWN_TALLY_BRANDS:
        if re.search(r"\b" + re.escape(b) + r"\b", raw_name, re.I):
            brand = b
            if b in ("FMTY", "ZAROOKY"):
                brand = "FORMENTY"
            elif b == "O GENERAL":
                brand = "GENERAL"
            elif b == "GOGREJ":
                brand = "GODREJ"
            elif b == "BLUESTAR":
                brand = "BLUE STAR"
            break

    if not brand and parent_group:
        for b in KNOWN_TALLY_BRANDS:
            if re.search(r"\b" + re.escape(b) + r"\b", parent_group, re.I):
                brand = b
                if b == "FMTY":
                    brand = "FORMENTY"
                break

    if not brand:
        if any(kw in raw_name.lower() or (parent_group and kw in parent_group.lower()) for kw in ["stand", "trolly", "trolley", "pipe", "cover", "rubber coupler", "gear teeth", "cutter", "switch", "jar", "motor"]):
            brand = "Local"
        elif parent_group and parent_group.upper() not in ("GENERAL", "LOCAL", "AC", "WM", "REF", "LED"):
            brand = parent_group
        else:
            first = raw_name.split()[0]
            if first.upper() in ("AC", "WM", "REF", "LED", "W/M", "STAND"):
                brand = "General"
            else:
                brand = first

    brand = (brand or "General").strip().upper()
    if brand == "GOGREJ":
        brand = "GODREJ"

    # 2. Extract Model Code
    model = raw_name
    # Strip leading category noise
    model = re.sub(r"^(?:AC|WM|REF|LED|W/M)\s+", "", model, flags=re.I).strip()

    # Strip leading brand if present in model
    if brand:
        model = re.sub(r"^" + re.escape(brand) + r"[:\s\-]+", "", model, flags=re.I).strip()
        if brand == "FORMENTY":
            model = re.sub(r"^(?:FMTY|FORMENTY)[:\s\-]+", "", model, flags=re.I).strip()

    # Strip trailing brand from model
    if brand:
        model = re.sub(r"[\s\-]+" + re.escape(brand) + r"\s*$", "", model, flags=re.I).strip()
        if brand == "FORMENTY":
            model = re.sub(r"[\s\-]+(?:FMTY|FORMENTY)\s*$", "", model, flags=re.I).strip()

    model = model.strip() or raw_name
    return brand, model


def parse_tally_date(date_str: Optional[str]) -> date:
    """
    Parses Tally date strings like '20261105' (YYYYMMDD), '2026-11-05', or '5-Nov-2026'.
    """
    if not date_str:
        return date.today()
    s = date_str.strip()
    if len(s) == 8 and s.isdigit():
        try:
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return date.today()


def format_date_for_tally(d: Optional[date]) -> str:
    """Format date as YYYYMMDD for Tally XML envelopes."""
    if not d:
        return ""
    return d.strftime("%Y%m%d")


def format_date_for_tdl(d: Optional[date]) -> Optional[str]:
    """Format date as d-Mmm-yyyy for TDL $$Date formula (e.g. 1-Apr-2026, 31-Mar-2027)."""
    if not d:
        return None
    return f"{d.day}-{d.strftime('%b')}-{d.year}"


def _clean_sv_company(company_name: Optional[str]) -> str:
    """Returns <SVCURRENTCOMPANY> XML tag only if valid non-empty, non-zero company name is given."""
    if not company_name:
        return ""
    c = company_name.strip()
    if not c or c == "0" or c.isdigit():
        return ""
    return f"<SVCURRENTCOMPANY>{escape_xml(c)}</SVCURRENTCOMPANY>"


# ---------------------------------------------------------------------------
# XML Request Generators
# ---------------------------------------------------------------------------

class TallyXmlBuilder:
    @staticmethod
    def build_company_list_request() -> str:
        # Strictly return pure TDL Company Collection: ZERO GUI or Report interference
        return TallyXmlBuilder.build_company_collection_request()

    @staticmethod
    def build_company_collection_request() -> str:
        return """<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>Company Collection</ID>
  </HEADER>
  <BODY>
    <DESC>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="Company Collection">
            <TYPE>Company</TYPE>
            <FETCH>Name, StartingFrom, EndingAt, Guid</FETCH>
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""

    @staticmethod
    def build_sales_vouchers_request(
        company_name: Optional[str] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        alter_id: Optional[int] = None,
        require_einvoice: bool = True,
    ) -> str:
        sv_company = _clean_sv_company(company_name)

        filters = []
        formulae = []

        # CRITICAL TALLY PRIME PERFORMANCE OPTIMIZATION:
        # Place AlterFilt FIRST so Tally's filter pipeline discards all historical vouchers
        # via integer index comparison ($AlterID > X) before executing slower formula checks.
        if alter_id is not None and alter_id >= 0:
            filters.append("<FILTER>AlterFilt</FILTER>")
            formulae.append(f'<SYSTEM TYPE="Formulae" NAME="AlterFilt">$AlterID &gt; {alter_id}</SYSTEM>')

        # Filter strictly by date right after AlterFilt so Tally discards out-of-range dates
        # BEFORE running slower sales/e-invoice UDF checks across historical vouchers.
        if from_date:
            tdl_from = format_date_for_tdl(from_date)
            filters.append("<FILTER>FromDateFilt</FILTER>")
            formulae.append(f'<SYSTEM TYPE="Formulae" NAME="FromDateFilt">$Date &gt;= $$Date:\'{tdl_from}\'</SYSTEM>')
        if to_date:
            tdl_to = format_date_for_tdl(to_date)
            filters.append("<FILTER>ToDateFilt</FILTER>")
            formulae.append(f'<SYSTEM TYPE="Formulae" NAME="ToDateFilt">$Date &lt;= $$Date:\'{tdl_to}\'</SYSTEM>')

        # Filter strictly for Sales invoices (or cancelled sales vouchers)
        filters.append("<FILTER>InvFilt</FILTER>")
        formulae.append('<SYSTEM TYPE="Formulae" NAME="InvFilt">$$IsSales:$VoucherTypeName AND ($IsInvoice OR $IsCancelled)</SYSTEM>')

        # Fetch only bills added to GST e-Invoice (IRN / Ack No present and IRN not cancelled), or cancelled bills
        if require_einvoice:
            filters.append("<FILTER>EInvFilt</FILTER>")
            formulae.append(
                '<SYSTEM TYPE="Formulae" NAME="EInvFilt">((NOT $$IsEmpty:$IRN OR NOT $$IsEmpty:$IRNAckNo) AND NOT $IRNCancelled) OR $IsCancelled</SYSTEM>'
            )

        filter_tags_str = "\n            ".join(filters)
        formulae_tags_str = "\n          ".join(formulae)
        sv_parts = []
        if sv_company:
            sv_parts.append(sv_company)
        if from_date:
            sv_parts.append(f"<SVFROMDATE>{from_date.strftime('%Y%m%d')}</SVFROMDATE>")
        if to_date:
            sv_parts.append(f"<SVTODATE>{to_date.strftime('%Y%m%d')}</SVTODATE>")
        sv_block = "<STATICVARIABLES>\n        " + "\n        ".join(sv_parts) + "\n      </STATICVARIABLES>" if sv_parts else ""

        # Strictly non-financial inventory fields only.
        # DO NOT fetch ALLINVENTORYENTRIES.* or BATCHALLOCATIONS.* wildcards, which force Tally Prime
        # to calculate internal rates, taxes, discounts, standard cost, ledger totals, etc., causing desktop lag.
        fetch_fields = (
            "VOUCHERNUMBER, VOUCHERTYPENAME, DATE, PARTYNAME, PARTYLEDGERNAME, ALTERID, MASTERID, GUID, "
            "STATENAME, PLACEOFSUPPLY, NARRATION, ISCANCELLED, ISDELETED, "
            "IRN, IRNACKNO, IRNACKDATE, IRNCANCELLED, "
            "BASICBUYERNAME, BASICBUYERADDRESS.LIST, ADDRESS.LIST, PARTYGSTIN, LEDGERGSTIN, "
            "ALLINVENTORYENTRIES.STOCKITEMNAME, ALLINVENTORYENTRIES.STOCKITEMID, ALLINVENTORYENTRIES.PARTNO, "
            "ALLINVENTORYENTRIES.ACTUALQTY, ALLINVENTORYENTRIES.BILLEDQTY, ALLINVENTORYENTRIES.UNIT, "
            "ALLINVENTORYENTRIES.PARENT, ALLINVENTORYENTRIES.STOCKGROUP, ALLINVENTORYENTRIES.GODOWNNAME, "
            "ALLINVENTORYENTRIES.BATCHALLOCATIONS.LIST, "
            "ALLINVENTORYENTRIES.BATCHALLOCATIONS.GODOWNNAME, ALLINVENTORYENTRIES.BATCHALLOCATIONS.BATCHNAME, "
            "ALLINVENTORYENTRIES.BATCHALLOCATIONS.ACTUALQTY, ALLINVENTORYENTRIES.BATCHALLOCATIONS.BILLEDQTY, "
            "INVENTORYENTRIES.STOCKITEMNAME, INVENTORYENTRIES.STOCKITEMID, INVENTORYENTRIES.PARTNO, "
            "INVENTORYENTRIES.ACTUALQTY, INVENTORYENTRIES.BILLEDQTY, INVENTORYENTRIES.UNIT, "
            "INVENTORYENTRIES.PARENT, INVENTORYENTRIES.STOCKGROUP, INVENTORYENTRIES.GODOWNNAME, "
            "INVENTORYENTRIES.BATCHALLOCATIONS.LIST, "
            "INVENTORYENTRIES.BATCHALLOCATIONS.GODOWNNAME, INVENTORYENTRIES.BATCHALLOCATIONS.BATCHNAME, "
            "INVENTORYENTRIES.BATCHALLOCATIONS.ACTUALQTY, INVENTORYENTRIES.BATCHALLOCATIONS.BILLEDQTY"
        )

        return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>SalesInvoiceCollection</ID>
  </HEADER>
  <BODY>
    <DESC>
      {sv_block}
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="SalesInvoiceCollection" ISINITIALIZE="Yes">
            <TYPE>Voucher</TYPE>
            <FETCH>{fetch_fields}</FETCH>
            {filter_tags_str}
          </COLLECTION>
          {formulae_tags_str}
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""

    @staticmethod
    def build_max_alter_id_request(
        company_name: Optional[str] = None,
        from_date: Optional[date] = None,
    ) -> str:
        """Lightweight TDL request fetching recent ALTERID values to seed incremental baseline without scanning full FY."""
        sv_parts = []
        sv_company = _clean_sv_company(company_name)
        if sv_company:
            sv_parts.append(sv_company)
        if from_date:
            sv_parts.append(f"<SVFROMDATE>{from_date.strftime('%Y%m%d')}</SVFROMDATE>")
        sv_block = "<STATICVARIABLES>\n        " + "\n        ".join(sv_parts) + "\n      </STATICVARIABLES>" if sv_parts else ""

        filters = []
        formulae = []
        if from_date:
            tdl_from = format_date_for_tdl(from_date)
            filters.append("<FILTER>FromDateFilt</FILTER>")
            formulae.append(f'<SYSTEM TYPE="Formulae" NAME="FromDateFilt">$Date &gt;= $$Date:\'{tdl_from}\'</SYSTEM>')
        filters.append("<FILTER>InvFilt</FILTER>")
        formulae.append('<SYSTEM TYPE="Formulae" NAME="InvFilt">$$IsSales:$VoucherTypeName AND ($IsInvoice OR $IsCancelled)</SYSTEM>')
        filter_tags_str = "\n            ".join(filters)
        formulae_tags_str = "\n          ".join(formulae)

        return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>MaxAlterIdCollection</ID>
  </HEADER>
  <BODY>
    <DESC>
      {sv_block}
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="MaxAlterIdCollection" ISINITIALIZE="Yes">
            <TYPE>Voucher</TYPE>
            <FETCH>ALTERID</FETCH>
            {filter_tags_str}
          </COLLECTION>
          {formulae_tags_str}
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""

    @staticmethod
    def build_fallback_voucher_register_request(
        company_name: Optional[str] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> str:
        # Strictly return pure TDL SalesInvoiceCollection: NEVER invoke Day Book or GUI reports
        return TallyXmlBuilder.build_sales_vouchers_request(
            company_name=company_name,
            from_date=from_date,
            to_date=to_date,
        )

    @staticmethod
    def build_stock_items_request(
        company_name: Optional[str] = None,
        alter_id: Optional[int] = None,
    ) -> str:
        sv_company = _clean_sv_company(company_name)
        sv_block = f"""<STATICVARIABLES>
        {sv_company}
      </STATICVARIABLES>""" if sv_company else ""
        is_init = ' ISINITIALIZE="Yes"' if alter_id is not None else ""
        filter_tag = "\n            <FILTER>AlterFilt</FILTER>" if alter_id is not None else ""
        formula_tag = (
            f'\n          <SYSTEM TYPE="Formulae" NAME="AlterFilt">$AlterID &gt; {alter_id}</SYSTEM>'
            if alter_id is not None
            else ""
        )
        return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>StockItemsCollection</ID>
  </HEADER>
  <BODY>
    <DESC>
      {sv_block}
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="StockItemsCollection"{is_init}>
            <TYPE>StockItem</TYPE>
            <FETCH>Name, Parent, Guid, PartNo, MailingName, BaseUnits, Description, AlterId</FETCH>{filter_tag}
          </COLLECTION>{formula_tag}
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""

    @staticmethod
    def build_max_stock_item_alter_id_request(company_name: Optional[str] = None) -> str:
        """Lightweight TDL request fetching only StockItem ALTERID values to seed incremental baseline."""
        sv_company = _clean_sv_company(company_name)
        sv_block = f"<STATICVARIABLES>\n        {sv_company}\n      </STATICVARIABLES>" if sv_company else ""
        return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>StockItemMaxAlterCollection</ID>
  </HEADER>
  <BODY>
    <DESC>
      {sv_block}
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="StockItemMaxAlterCollection" ISINITIALIZE="Yes">
            <TYPE>StockItem</TYPE>
            <FETCH>ALTERID</FETCH>
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""

    @staticmethod
    def build_stock_groups_request(company_name: Optional[str] = None) -> str:
        sv_company = _clean_sv_company(company_name)
        sv_block = f"""<STATICVARIABLES>
        {sv_company}
      </STATICVARIABLES>""" if sv_company else ""
        return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>StockGroupsCollection</ID>
  </HEADER>
  <BODY>
    <DESC>
      {sv_block}
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="StockGroupsCollection">
            <TYPE>StockGroup</TYPE>
            <FETCH>Name, Parent, Guid</FETCH>
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""

    @staticmethod
    def build_ledgers_request(company_name: Optional[str] = None) -> str:
        sv_company = _clean_sv_company(company_name)
        sv_block = f"""<STATICVARIABLES>
        {sv_company}
      </STATICVARIABLES>""" if sv_company else ""
        return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>DebtorsCollection</ID>
  </HEADER>
  <BODY>
    <DESC>
      {sv_block}
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="DebtorsCollection">
            <TYPE>Ledger</TYPE>
            <CHILDOF>Sundry Debtors</CHILDOF>
            <BELONGSTO>Yes</BELONGSTO>
            <FETCH>Name, Parent, Guid, PartyGSTIN, LedgerGSTIN, LedgerPhone, LedgerMobile, LedgerContact, Email, StateName, LedStateName, Pincode, Address.List, LedMailingDetails.List, LedGSTRegDetails.List</FETCH>
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""


# ---------------------------------------------------------------------------
# XML Response Parser
# ---------------------------------------------------------------------------

class TallyXmlParser:
    @staticmethod
    def parse_companies(xml_content: str) -> List[Dict[str, Any]]:
        """Extract open company list from Tally XML response."""
        companies: List[Dict[str, Any]] = []
        if not xml_content or not xml_content.strip():
            return companies

        xml_clean = sanitize_tally_xml(xml_content)
        try:
            root = ET.fromstring(xml_clean)
        except ET.ParseError as e:
            logger.warning(f"Error parsing company XML from Tally: {e}")
            return companies

        seen_names = set()

        # 1. Check for current active company in Day Book / Tally envelope
        cur_comp = root.findtext(".//SVCURRENTCOMPANY")
        if cur_comp and cur_comp.strip() and not cur_comp.strip().isdigit() and cur_comp.strip() != "0":
            name = cur_comp.strip()
            seen_names.add(name)
            companies.append({"name": name})

        # 2. Check for real COMPANY tags in collection/reports (skip CMPINFO schema header counts)
        for comp in root.iter("COMPANY"):
            name = comp.attrib.get("NAME") or clean_xml_text(comp.find("NAME"))
            if not name:
                rem = comp.find("REMOTECMPINFO.LIST")
                if rem is not None:
                    name = clean_xml_text(rem.find("NAME"))
            if not name and comp.text and not comp.text.strip().isdigit() and len(comp.text.strip()) > 2:
                name = clean_xml_text(comp)

            if (
                name
                and name not in seen_names
                and name not in ("List of Companies", "XML", "0")
                and not name.isdigit()
                and len(name) > 1
                and not (len(name) == 36 and name.count("-") == 4)
            ):
                seen_names.add(name)
                start_from = clean_xml_text(comp.find("STARTINGFROM"))
                end_at = clean_xml_text(comp.find("ENDINGAT"))
                companies.append({
                    "name": name,
                    "starting_from": start_from or None,
                    "ending_at": end_at or None,
                })

        # 3. Check for Tally List of Companies report layout
        if not companies:
            for item in root.iter("REMOTECMPINFO.LIST"):
                name = clean_xml_text(item.find("NAME"))
                if (
                    name
                    and name not in seen_names
                    and not (len(name) == 36 and name.count("-") == 4)
                ):
                    seen_names.add(name)
                    companies.append({
                        "name": name,
                        "starting_from": clean_xml_text(item.find("STARTINGFROM")) or None,
                        "ending_at": clean_xml_text(item.find("ENDINGAT")) or None,
                    })

        return companies

    @staticmethod
    def parse_sales_vouchers(
        xml_content: str, default_company: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Parses sales vouchers from Tally XML response.
        SECURITY GUARANTEE: Never extracts any Rate, Amount, Tax, Discount, or financial data!
        """
        vouchers: List[Dict[str, Any]] = []
        if not xml_content or not xml_content.strip():
            return vouchers

        xml_clean = sanitize_tally_xml(xml_content)
        try:
            root = ET.fromstring(xml_clean)
        except ET.ParseError as e:
            logger.warning(f"Error parsing voucher XML from Tally: {e}")
            return vouchers

        detected_company = root.findtext(".//SVCURRENTCOMPANY") or default_company

        for vch in root.iter("VOUCHER"):
            vch_type = clean_xml_text(vch.find("VOUCHERTYPENAME")) or vch.attrib.get("VCHTYPE", "")

            # Exclude non-sales vouchers (purchase, payment, receipt, contra, journal, orders, notes, stock transfers)
            vch_type_l = vch_type.lower().strip()
            non_sales_tokens = (
                "purchase", "payment", "receipt", "contra", "journal", "memorandum",
                "credit note", "debit note", "sales order", "delivery note", "rejection",
                "physical stock", "material", "quotation", "proforma", "attendance", "payroll",
            )
            if vch_type_l and any(tok in vch_type_l for tok in non_sales_tokens):
                continue

            # Status flags
            is_cancelled = (
                clean_xml_text(vch.find("ISCANCELLED")).lower() in ("yes", "true", "1")
                or vch.attrib.get("ACTION", "").lower() == "cancel"
            )
            is_deleted = (
                clean_xml_text(vch.find("ISDELETED")).lower() in ("yes", "true", "1")
                or vch.attrib.get("ACTION", "").lower() == "delete"
            )

            # Only process vouchers that contain billed inventory items (goods dispatched to customers),
            # unless it is cancelled or deleted in Tally so cancellation can be synchronized to GA STOCK
            inv_nodes = list(vch.findall("ALLINVENTORYENTRIES.LIST")) + list(vch.findall("INVENTORYENTRIES.LIST"))
            if not inv_nodes and not (is_cancelled or is_deleted):
                continue

            # 1. Identifier extraction
            guid = clean_xml_text(vch.find("GUID")) or vch.attrib.get("REMOTEID") or vch.attrib.get("VCHKEY")
            vch_num = clean_xml_text(vch.find("VOUCHERNUMBER")) or vch.attrib.get("VCHKEY", "BILL")
            raw_date = clean_xml_text(vch.find("DATE"))
            parsed_date = parse_tally_date(raw_date)

            # Fallback deterministic GUID if Tally did not provide one
            if not guid:
                guid = f"TALLY-{detected_company or 'GA'}-{vch_num}-{raw_date}"

            alter_id_str = clean_xml_text(vch.find("ALTERID"))
            alter_id = int(alter_id_str) if alter_id_str and alter_id_str.isdigit() else None

            master_id_str = clean_xml_text(vch.find("MASTERID"))
            master_id = int(master_id_str) if master_id_str and master_id_str.isdigit() else None

            # 2. Party & Buyer Information
            party_name = (
                clean_xml_text(vch.find("PARTYNAME"))
                or clean_xml_text(vch.find("PARTYLEDGERNAME"))
                or clean_xml_text(vch.find("BASICBUYERNAME"))
                or "Unknown Party"
            )
            party_ledger_name = clean_xml_text(vch.find("PARTYLEDGERNAME")) or None
            buyer_name = clean_xml_text(vch.find("BASICBUYERNAME")) or None
            state_name = clean_xml_text(vch.find("STATENAME")) or clean_xml_text(vch.find("PLACEOFSUPPLY")) or None

            # Party GSTIN, Phone, Pincode
            party_gstin = extract_gstin_from_element(vch)
            phone = clean_xml_text(vch.find("PHONENUMBER")) or clean_xml_text(vch.find("LEDGERPHONE")) or None
            pincode = clean_xml_text(vch.find("PINCODE")) or clean_xml_text(vch.find("BASICBUYERPINCODE")) or None

            # Address list (check ADDRESS.LIST, BASICBUYERADDRESS.LIST, CONSIGNEEADDRESS.LIST)
            address_lines = []
            for a_tag in ("ADDRESS.LIST", "BASICBUYERADDRESS.LIST", "CONSIGNEEADDRESS.LIST"):
                addr_list = vch.find(a_tag)
                if addr_list is not None:
                    for a in addr_list.iter("ADDRESS"):
                        txt = clean_xml_text(a)
                        if txt and txt not in address_lines:
                            address_lines.append(txt)
            address = ", ".join(address_lines) if address_lines else None

            # 3. Narration & e-Invoice metadata (non-financial)
            narration = clean_xml_text(vch.find("NARRATION")) or None
            irn = clean_xml_text(vch.find("IRN")) or None
            irn_ack_no = clean_xml_text(vch.find("IRNACKNO")) or None
            irn_ack_date = clean_xml_text(vch.find("IRNACKDATE")) or None
            irn_cancelled = clean_xml_text(vch.find("IRNCANCELLED")).lower() in ("yes", "true", "1")
            has_einvoice = bool((irn or irn_ack_no) and not irn_cancelled)

            # 4. Inventory items extraction (STRICTLY NON-FINANCIAL)
            items: List[Dict[str, Any]] = []

            for inv in inv_nodes:
                stock_name = clean_xml_text(inv.find("STOCKITEMNAME"))
                if not stock_name:
                    continue  # skip non-inventory ledger lines

                item_code = (
                    clean_xml_text(inv.find("STOCKITEMID"))
                    or clean_xml_text(inv.find("PARTNO"))
                    or clean_xml_text(inv.find("STOCKITEMCODE"))
                    or None
                )

                # Quantities and units
                raw_qty = clean_xml_text(inv.find("ACTUALQTY")) or clean_xml_text(inv.find("BILLEDQTY"))
                qty, uom_from_qty = parse_tally_quantity(raw_qty)
                uom = clean_xml_text(inv.find("UNIT")) or uom_from_qty

                # Godown and batch allocations
                godown_name = None
                batch_name = None
                batches: List[Dict[str, Any]] = []

                batch_nodes = inv.findall("BATCHALLOCATIONS.LIST")
                for b in batch_nodes:
                    b_godown = clean_xml_text(b.find("GODOWNNAME"))
                    b_batch = clean_xml_text(b.find("BATCHNAME"))
                    b_raw_qty = clean_xml_text(b.find("ACTUALQTY")) or clean_xml_text(b.find("BILLEDQTY"))
                    b_qty, b_uom = parse_tally_quantity(b_raw_qty)

                    if not godown_name and b_godown:
                        godown_name = b_godown
                    if not batch_name and b_batch and b_batch.lower() != "primary batch":
                        batch_name = b_batch

                    batches.append({
                        "godown": b_godown or None,
                        "batch": b_batch or None,
                        "quantity": b_qty,
                        "uom": b_uom or uom,
                    })

                # Check top-level godown if not found in batch allocations
                if not godown_name:
                    godown_name = clean_xml_text(inv.find("GODOWNNAME")) or None

                category_name = (
                    clean_xml_text(inv.find("PARENT"))
                    or clean_xml_text(inv.find("STOCKGROUP"))
                    or clean_xml_text(inv.find("HSNSTOCKGROUPSOURCE"))
                    or clean_xml_text(inv.find("GSTSTOCKGROUPSOURCE"))
                    or clean_xml_text(inv.find("CATEGORY"))
                    or None
                )

                items.append({
                    "item_name": stock_name,
                    "item_code": item_code,
                    "category_name": category_name,
                    "quantity": qty,
                    "uom": uom,
                    "raw_qty_text": raw_qty or None,
                    "godown_name": godown_name,
                    "batch_name": batch_name,
                    "batch_details": {"allocations": batches} if len(batches) > 1 else None,
                })

            raw_meta: Dict[str, Any] = {}
            if narration:
                raw_meta["narration"] = narration
            if irn:
                raw_meta["irn"] = irn
            if irn_ack_no:
                raw_meta["irn_ack_no"] = irn_ack_no
            if irn_ack_date:
                raw_meta["irn_ack_date"] = irn_ack_date

            vouchers.append({
                "guid": guid,
                "alter_id": alter_id,
                "master_id": master_id,
                "voucher_number": vch_num or "VCH-UNNUMBERED",
                "voucher_date": parsed_date,
                "voucher_type": vch_type or "Sales",
                "party_name": party_name,
                "party_ledger_name": party_ledger_name,
                "buyer_name": buyer_name,
                "address": address,
                "state_name": state_name,
                "party_gstin": party_gstin,
                "phone": phone,
                "pincode": pincode,
                "company_name": detected_company or default_company,
                "is_cancelled": is_cancelled,
                "is_deleted": is_deleted,
                "has_einvoice": has_einvoice,
                "irn": irn,
                "irn_ack_no": irn_ack_no,
                "irn_cancelled": irn_cancelled,
                "notes": narration,
                "raw_metadata": raw_meta or None,
                "items": items,
            })

        return vouchers

    @staticmethod
    def parse_stock_groups(xml_content: str) -> List[Dict[str, Any]]:
        """
        Parses Stock Groups from Tally XML response into categories.
        STRICTLY NO FINANCIAL DATA.
        """
        groups: List[Dict[str, Any]] = []
        if not xml_content or not xml_content.strip():
            return groups

        xml_clean = sanitize_tally_xml(xml_content)
        try:
            root = ET.fromstring(xml_clean)
        except Exception as e:
            logger.warning(f"Failed to parse Stock Groups XML: {e}")
            return groups

        nodes = list(root.iter("STOCKGROUP")) or list(root.iter("GROUP"))
        if not nodes:
            # Fallback for untyped or namespaced nodes
            nodes = [sg for sg in root.iter() if sg.tag.upper().split("}")[-1] in ("STOCKGROUP", "GROUP")]

        for sg in nodes:
            name = clean_xml_text(sg.find("NAME")) or sg.attrib.get("NAME")
            if not name or name.strip().lower() in ("primary", ""):
                continue

            parent = clean_xml_text(sg.find("PARENT"))
            guid = clean_xml_text(sg.find("GUID")) or sg.attrib.get("GUID")

            groups.append({
                "name": name.strip(),
                "parent": parent.strip() if parent else None,
                "guid": guid.strip() if guid else None,
            })

        return groups

    @staticmethod
    def parse_stock_items(xml_content: str) -> List[Dict[str, Any]]:
        """
        Parses Stock Items from Tally XML response into products.
        STRICTLY NO FINANCIAL DATA.
        """
        items: List[Dict[str, Any]] = []
        if not xml_content or not xml_content.strip():
            return items

        xml_clean = sanitize_tally_xml(xml_content)
        try:
            root = ET.fromstring(xml_clean)
        except Exception as e:
            logger.warning(f"Failed to parse Stock Items XML: {e}")
            return items

        si_nodes = list(root.iter("STOCKITEM")) or list(root.iter("ITEM"))
        if not si_nodes:
            si_nodes = [si for si in root.iter() if si.tag.upper().split("}")[-1] in ("STOCKITEM", "ITEM")]

        for si in si_nodes:
            name = clean_xml_text(si.find("NAME")) or si.attrib.get("NAME")
            if not name or not name.strip():
                continue

            parent = clean_xml_text(si.find("PARENT"))
            part_no = clean_xml_text(si.find("PARTNO")) or clean_xml_text(si.find("MAILINGNAME"))
            base_units = clean_xml_text(si.find("BASEUNITS")) or "piece"
            description = clean_xml_text(si.find("DESCRIPTION"))
            guid = clean_xml_text(si.find("GUID")) or si.attrib.get("GUID")
            alter_id = clean_xml_text(si.find("ALTERID"))

            items.append({
                "name": name.strip(),
                "parent_group": parent.strip() if parent else None,
                "part_number": part_no.strip() if part_no else None,
                "unit": base_units.strip() if base_units else "piece",
                "description": description.strip() if description else None,
                "guid": guid.strip() if guid else None,
                "alter_id": int(alter_id) if alter_id and alter_id.isdigit() else None,
            })

        return items

    @staticmethod
    def parse_ledgers(xml_content: str) -> List[Dict[str, Any]]:
        """
        Parses customer / debtor ledgers from Tally XML response into shop records.
        Extracts complete details: GSTIN, address lines, state, pincode, phone, email, contact person.
        STRICTLY NO FINANCIAL DATA.
        """
        ledgers: List[Dict[str, Any]] = []
        if not xml_content or not xml_content.strip():
            return ledgers

        xml_clean = sanitize_tally_xml(xml_content)
        try:
            root = ET.fromstring(xml_clean)
        except Exception as e:
            logger.warning(f"Failed to parse Ledgers XML: {e}")
            return ledgers

        ledger_nodes = list(root.iter("LEDGER"))
        if not ledger_nodes:
            ledger_nodes = [node for node in root.iter() if node.tag.upper().split("}")[-1] == "LEDGER"]

        for node in ledger_nodes:
            name = clean_xml_text(node.find("NAME")) or node.attrib.get("NAME")
            if not name or not name.strip():
                continue

            guid = clean_xml_text(node.find("GUID")) or node.attrib.get("GUID")
            parent = clean_xml_text(node.find("PARENT")) or ""

            # Check GSTIN (including nested LEDGSTREGDETAILS and MAILINGDETAILS)
            gstin = extract_gstin_from_element(node)

            # Check Address
            address_lines = []
            for a_tag in ("ADDRESS.LIST", "MAILINGDETAILS.LIST"):
                addr_list = node.find(a_tag)
                if addr_list is not None:
                    for a in addr_list.iter("ADDRESS"):
                        txt = clean_xml_text(a)
                        if txt and txt not in address_lines:
                            address_lines.append(txt)
            if not address_lines:
                for a in node.iter("ADDRESS"):
                    txt = clean_xml_text(a)
                    if txt and txt not in address_lines:
                        address_lines.append(txt)
            address = ", ".join(address_lines) if address_lines else None

            # State & Pincode
            state = clean_xml_text(node.find("STATENAME")) or clean_xml_text(node.find("LEDSTATENAME")) or None
            pincode = clean_xml_text(node.find("PINCODE")) or clean_xml_text(node.find("LEDPINCODE")) or None

            # Phone / Mobile
            phone = (
                clean_xml_text(node.find("LEDGERPHONE"))
                or clean_xml_text(node.find("PHONENUMBER"))
                or clean_xml_text(node.find("LEDGERMOBILE"))
                or clean_xml_text(node.find("MOBILENUMBER"))
                or None
            )

            # Contact person & Email
            contact_person = clean_xml_text(node.find("LEDGERCONTACT")) or clean_xml_text(node.find("CONTACTPERSON")) or None
            email = clean_xml_text(node.find("EMAIL")) or None

            ledgers.append({
                "name": name.strip(),
                "guid": guid.strip() if guid else None,
                "parent": parent.strip() if parent else None,
                "gstin": gstin.strip() if gstin else None,
                "address": address.strip() if address else None,
                "state": state.strip() if state else None,
                "pincode": pincode.strip() if pincode else None,
                "phone": phone.strip() if phone else None,
                "contact_person": contact_person.strip() if contact_person else None,
                "email": email.strip() if email else None,
            })

        return ledgers


# ---------------------------------------------------------------------------
# HTTP Client to Tally
# ---------------------------------------------------------------------------

class TallyHttpClient:
    _unauthorized_endpoints: Dict[str, str] = {}

    @classmethod
    def mark_unauthorized(cls, url: str, reason: str) -> None:
        cls._unauthorized_endpoints[url] = reason

    @classmethod
    def clear_unauthorized(cls, url: Optional[str] = None) -> None:
        if url is None:
            cls._unauthorized_endpoints.clear()
        else:
            cls._unauthorized_endpoints.pop(url, None)

    @classmethod
    def is_unauthorized_url(cls, url: str) -> Optional[str]:
        return cls._unauthorized_endpoints.get(url)

    @staticmethod
    def get_url(host: str, port: int, tally_url: Optional[str] = None) -> str:
        if tally_url and tally_url.strip():
            url = tally_url.strip()
            if not url.startswith("http://") and not url.startswith("https://"):
                url = f"http://{url}"
            return url.rstrip("/")
        clean_host = host.strip() if host else "localhost"
        if clean_host.startswith("http://") or clean_host.startswith("https://"):
            return f"{clean_host}:{port}".rstrip("/")
        return f"http://{clean_host}:{port}"

    @staticmethod
    def _has_unauthorized_error(xml_text: str) -> bool:
        if not xml_text:
            return False
        lower = xml_text.lower()
        if "unauthorized access" in lower:
            return True
        if xml_text.strip().lower().startswith("unauthorized"):
            return True
        return bool(
            re.search(
                r"<lineerror>[^<]*(?:unauthorized|access\s*denied|invalid\s*user|security)",
                xml_text,
                re.IGNORECASE,
            )
        )

    @classmethod
    async def post_xml(
        cls,
        host: str,
        port: int,
        xml_payload: str,
        tally_url: Optional[str] = None,
        timeout: float = 10.0,
    ) -> str:
        url = cls.get_url(host, port, tally_url)
        unauth_reason = cls._unauthorized_endpoints.get(url)
        if unauth_reason is not None:
            raise PermissionError(unauth_reason)

        headers = {
            "Content-Type": "application/xml; charset=utf-8",
            "Accept": "application/xml",
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, content=xml_payload.encode("utf-8"), headers=headers)
            if resp.status_code in (401, 403) or cls._has_unauthorized_error(resp.text):
                reason = (
                    f"TallyPrime at {url} returned Unauthorized Access "
                    "(company not logged in or security blocked). Fetching stopped until reconnected."
                )
                cls.mark_unauthorized(url, reason)
                raise PermissionError(reason)
            resp.raise_for_status()
            return resp.text

    @classmethod
    async def test_connection(
        cls,
        host: str,
        port: int,
        tally_url: Optional[str] = None,
        timeout: float = 2.0,
        allow_unauthorized_retry: bool = False,
    ) -> Tuple[bool, str, List[Dict[str, Any]]]:
        """Tests if Tally is online and extracts list of open companies."""
        url = cls.get_url(host, port, tally_url)
        if allow_unauthorized_retry:
            cls.clear_unauthorized(url)
        elif url in cls._unauthorized_endpoints:
            return False, cls._unauthorized_endpoints[url], []

        try:
            req_xml = TallyXmlBuilder.build_company_collection_request()
            resp_xml = await cls.post_xml(host, port, req_xml, tally_url, timeout=timeout)
            companies = TallyXmlParser.parse_companies(resp_xml)
            return True, "Successfully connected to TallyPrime.", companies
        except PermissionError as pe:
            return False, str(pe), []
        except httpx.ConnectError:
            return False, f"Cannot connect to Tally at {url}. Make sure TallyPrime is open with port {port} enabled.", []
        except httpx.TimeoutException:
            return False, f"Connection to Tally timed out after {timeout}s at {url}.", []
        except Exception as e:
            return False, f"Tally connection error: {str(e)}", []

    @classmethod
    async def probe_endpoints(
        cls,
        endpoints: List[Tuple[str, int, Optional[str]]],
        timeout: float = 2.0,
        allow_unauthorized_retry: bool = False,
    ) -> List[Tuple[str, int, Optional[str], bool, str, List[Dict[str, Any]]]]:
        """Probes multiple Tally endpoints concurrently and returns status + open companies for each."""
        async def _probe_one(ep: Tuple[str, int, Optional[str]]):
            h, p, u = ep
            ok, msg, comps = await cls.test_connection(
                h,
                p,
                u,
                timeout=timeout,
                allow_unauthorized_retry=allow_unauthorized_retry,
            )
            return (h, p, u, ok, msg, comps)

        return list(await asyncio.gather(*(_probe_one(ep) for ep in endpoints)))


# ---------------------------------------------------------------------------
# Database Sync Manager
# ---------------------------------------------------------------------------

class TallySyncService:
    _endpoint_alter_ids: Dict[str, int] = {}
    _alter_cache_loaded: bool = False
    _alter_cache_file: Path = Path(__file__).resolve().parents[2] / ".tally_alter_cache.json"
    _last_probe_states: Dict[str, Tuple[bool, Tuple[str, ...]]] = {}
    _cached_probe_results: Optional[List[Tuple[str, int, Optional[str], bool, str, List[Dict[str, Any]]]]] = None
    _cached_probe_at: float = 0.0
    _endpoint_cooldown_until: Dict[str, float] = {}
    _last_full_alter_poll_at: Dict[str, float] = {}
    _startup_today_reconciled_keys: set[str] = set()
    _verified_alter_keys: set[str] = set()
    _discovered_endpoints: List[Tuple[str, int, Optional[str]]] = []
    _last_discovery_at: float = 0.0
    _PROBE_CACHE_TTL_SEC: float = 180.0
    _EMPTY_COMPANY_PROBE_TTL_SEC: float = 120.0
    _ENDPOINT_ERROR_COOLDOWN_SEC: float = 30.0
    _TIMEOUT_COOLDOWN_SEC: float = 180.0
    _SLOW_RESPONSE_THRESHOLD_SEC: float = 3.0
    _SLOW_RESPONSE_COOLDOWN_SEC: float = 60.0
    _STOCK_ITEM_POLL_INTERVAL_SEC: float = 300.0
    _FULL_ALTER_SWEEP_SEC: float = 120.0
    _skipped_archived_logged: set[str] = set()

    @staticmethod
    def _indian_fy_end_year(dt: date) -> int:
        """Indian Financial Year runs Apr 1 (year Y) to Mar 31 (year Y+1)."""
        return dt.year + 1 if dt.month >= 4 else dt.year

    @staticmethod
    def _extract_fy_end_year(name: str) -> Optional[int]:
        """Extract ending calendar year from FY suffixes like '2024-25' or '2025-2026'."""
        m = re.search(r"(?:^|\D)(20\d{2})\s*[-/]\s*(\d{2,4})(?:\D|$)", name or "")
        if not m:
            return None
        start_yr = int(m.group(1))
        end_part = m.group(2)
        end_yr = int(end_part) if len(end_part) == 4 else (start_yr // 100) * 100 + int(end_part)
        return end_yr

    @classmethod
    def _company_fy_end_year(
        cls,
        comp_name: str,
        comp_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """Determine Indian FY ending year (Apr 1 - Mar 31) from Tally dates or company name."""
        if comp_meta:
            for field in ("ending_at", "starting_from"):
                raw_val = comp_meta.get(field)
                if raw_val:
                    try:
                        return cls._indian_fy_end_year(parse_tally_date(raw_val))
                    except Exception:
                        pass
        return cls._extract_fy_end_year(comp_name)

    @classmethod
    def _is_archived_old_company(
        cls,
        base_url: str,
        comp_name: str,
        ep_companies: List[Dict[str, Any]],
    ) -> bool:
        """
        Detect newly opened archived FY companies (e.g. 'GLOBAL AGENCIES - 2024-25' opened just
        to inspect past accounts) so background 8s polling never freezes TallyPrime on them.
        Uses Indian Financial Year (April 1 to next year March 31).
        Already-tracked companies in _endpoint_alter_ids are never skipped.
        """
        alter_key = f"{base_url}|{comp_name}"
        if alter_key in cls._endpoint_alter_ids or f"stockitem|{alter_key}" in cls._endpoint_alter_ids:
            return False

        comp_meta = next((c for c in ep_companies if (c.get("name") or "").strip() == comp_name), None)
        comp_end_yr = cls._company_fy_end_year(comp_name, comp_meta)
        if comp_end_yr is None:
            return False

        known_years: List[int] = []
        for k in cls._endpoint_alter_ids.keys():
            parts = k.split("|")
            if parts:
                fy_yr = cls._extract_fy_end_year(parts[-1])
                if fy_yr:
                    known_years.append(fy_yr)

        for c in ep_companies:
            c_yr = cls._company_fy_end_year(c.get("name") or "", c)
            if c_yr:
                known_years.append(c_yr)

        current_fy_end = cls._indian_fy_end_year(date.today())
        max_known_yr = max(known_years) if known_years else None
        if comp_end_yr < (current_fy_end - 1):
            return True
        if max_known_yr is not None and comp_end_yr < max_known_yr:
            return True
        return False

    @staticmethod
    def _extract_open_company_names(ep_companies: List[Dict[str, Any]]) -> List[str]:
        return [
            c["name"].strip()
            for c in ep_companies
            if c.get("name") and c["name"].strip() != "0" and not c["name"].strip().isdigit()
        ]

    @classmethod
    def _resolve_target_companies(
        cls,
        ep_companies: List[Dict[str, Any]],
        requested_company: Optional[str] = None,
    ) -> List[str]:
        """
        Returns open company names on an endpoint, or [] if no company is open yet.
        Never falls back to a default company name when Tally has no company loaded,
        so TallyPrime never shows 'Unauthorized Access' at the company login screen.
        """
        open_names = cls._extract_open_company_names(ep_companies)
        if not open_names:
            return []
        if requested_company:
            return [requested_company] if requested_company in open_names else []
        return list(dict.fromkeys(open_names))

    @classmethod
    async def _get_probe_results(
        cls,
        endpoints: List[Tuple[str, int, Optional[str]]],
        force_probe: bool = False,
        timeout: float = 3.0,
    ) -> List[Tuple[str, int, Optional[str], bool, str, List[Dict[str, Any]]]]:
        now_ts = time.time()
        cached = cls._cached_probe_results
        if not force_probe and cached is not None:
            has_open_company = any(
                p[3] and cls._extract_open_company_names(p[5])
                for p in cached
            )
            ttl = cls._PROBE_CACHE_TTL_SEC if has_open_company else cls._EMPTY_COMPANY_PROBE_TTL_SEC
            if (now_ts - cls._cached_probe_at) < ttl:
                return cached

        probe_results = await TallyHttpClient.probe_endpoints(
            endpoints,
            timeout=timeout,
            allow_unauthorized_retry=force_probe,
        )
        cls._cached_probe_results = probe_results
        cls._cached_probe_at = now_ts
        cls._log_probe_statuses(probe_results, force_log=force_probe)
        return probe_results

    @classmethod
    async def discover_lan_endpoints(cls, subnet_prefix: str = "192.168.1", force: bool = False) -> List[Tuple[str, int, Optional[str]]]:
        """
        Quickly scans the local /24 subnet for any Tally instances with port 9000 open.
        This ensures that if a Tally PC's IP changes via router DHCP, GA STOCK
        automatically rediscovers it without manual re-configuration.
        Cached for 60 seconds.
        """
        now = time.time()
        if not force and (now - cls._last_discovery_at) < 60.0 and cls._discovered_endpoints:
            return cls._discovered_endpoints

        import socket
        loop = asyncio.get_running_loop()

        def _check_ip(host: str, port: int = 9000) -> Optional[str]:
            s = socket.socket()
            s.settimeout(0.25)
            try:
                s.connect((host, port))
                return host
            except Exception:
                return None
            finally:
                s.close()

        tasks = [loop.run_in_executor(None, _check_ip, f"{subnet_prefix}.{i}", 9000) for i in range(1, 255)]
        results = await asyncio.gather(*tasks)
        found_ips = [r for r in results if r]

        cls._discovered_endpoints = [(ip, 9000, None) for ip in found_ips]
        cls._last_discovery_at = now
        return cls._discovered_endpoints

    @classmethod
    async def _fetch_company_max_alter_id(
        cls,
        ep_host: str,
        ep_port: int,
        ep_url: Optional[str],
        comp: Optional[str],
    ) -> Optional[int]:
        """Lightweight read-only query fetching max Sales AlterID for recent days of a Tally host+company."""
        try:
            recent_from = date.today() - timedelta(days=10)
            seed_req = TallyXmlBuilder.build_max_alter_id_request(comp, from_date=recent_from)
            seed_xml = await TallyHttpClient.post_xml(ep_host, ep_port, seed_req, ep_url, timeout=15.0)
            seed_root = ET.fromstring(sanitize_tally_xml(seed_xml))
            seed_alters = [
                int(el.text.strip())
                for el in seed_root.iter("ALTERID")
                if el.text and el.text.strip().isdigit()
            ]
            return max(seed_alters) if seed_alters else 0
        except Exception as se:
            logger.debug(f"[TallySync] Max AlterID lookup skipped for {comp}: {se}")
            return None

    @classmethod
    def _load_alter_cache(cls) -> None:
        if cls._alter_cache_loaded:
            return
        cls._alter_cache_loaded = True
        try:
            if cls._alter_cache_file.exists():
                raw = json.loads(cls._alter_cache_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(k, str) and isinstance(v, int) and v >= 0:
                            cls._endpoint_alter_ids[k] = v
        except Exception as e:
            logger.debug(f"[TallySync] Could not load alter cache: {e}")

    @classmethod
    def _save_alter_cache(cls) -> None:
        try:
            cls._alter_cache_file.write_text(
                json.dumps(cls._endpoint_alter_ids, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.debug(f"[TallySync] Could not save alter cache: {e}")

    @classmethod
    def _log_probe_statuses(
        cls,
        probe_results: List[Tuple[str, int, Optional[str], bool, str, List[Dict[str, Any]]]],
        force_log: bool = False,
    ) -> None:
        connected_count = sum(1 for p in probe_results if p[3])
        total_count = len(probe_results)
        any_changed = False

        for ep_host, ep_port, ep_url, ok, msg, ep_companies in probe_results:
            ep_label = ep_url or f"{ep_host}:{ep_port}"
            comp_names = tuple(
                c["name"].strip()
                for c in ep_companies
                if c.get("name") and c["name"].strip() != "0" and not c["name"].strip().isdigit()
            )
            state_sig = (ok, comp_names)
            prev_sig = cls._last_probe_states.get(ep_label)
            if force_log or prev_sig != state_sig:
                any_changed = True
                cls._last_probe_states[ep_label] = state_sig
                if ok:
                    comp_str = ", ".join(comp_names) if comp_names else "No company open"
                    logger.info(f"[TallySync] {ep_label} -> CONNECTED (Companies: {comp_str})")
                else:
                    logger.warning(f"[TallySync] {ep_label} -> DISCONNECTED ({msg})")

        if any_changed:
            logger.info(f"[TallySync] Tally Connection Summary: {connected_count}/{total_count} host(s) connected.")

    _TALLY_SETTINGS_FILE = Path(__file__).resolve().parent.parent.parent / "tally_settings.json"

    @classmethod
    def get_tally_settings(cls) -> Dict[str, Any]:
        defaults = {
            "auto_sync": True,
            "enable_tally_1": True,
            "enable_tally_2": True,
        }
        try:
            if cls._TALLY_SETTINGS_FILE.exists():
                with open(cls._TALLY_SETTINGS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    defaults.update(data)
        except Exception as e:
            logger.debug(f"[TallySync] Error reading tally_settings.json: {e}")
        return defaults

    @classmethod
    def save_tally_settings(cls, updates: Dict[str, Any]) -> Dict[str, Any]:
        curr = cls.get_tally_settings()
        curr.update(updates)
        try:
            with open(cls._TALLY_SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(curr, f, indent=2)
        except Exception as e:
            logger.error(f"[TallySync] Error saving tally_settings.json: {e}")
        return curr

    # Precompiled regexes for dual-serial detection
    _RE_AC_START = re.compile(r"^AC[\s\-_/(\[]", re.IGNORECASE)
    _RE_AC_END = re.compile(r"[\s\-_/(\]]AC$", re.IGNORECASE)
    _RE_AC_WORD = re.compile(r"\bAC\b", re.IGNORECASE)
    _RE_AC_ANY_COMBO = re.compile(
        r"(?:\bAC\b|\bAC(?=\d|[\(\[/\-_]|\*)|(?<=\d)AC\b|(?<=\d[TK])AC\b|(?<=\*)AC\b)",
        re.IGNORECASE,
    )
    _RE_GENERAL_PREFIX = re.compile(r"^(ASGA|ASGG|AOGA|AOGG|AUG|AOG|ASG)", re.IGNORECASE)
    _RE_FM_SERIES = re.compile(r"^FM\s*(12|13|15|18)", re.IGNORECASE)
    _RE_SAC_WORD = re.compile(r"\bSAC\b", re.IGNORECASE)
    _RE_MODEL_PREFIX = re.compile(r"^(12K|18K|24K|CAI|CAS|CI|CO|INDUS|GXI|ALPHA|HYBRIDJET)", re.IGNORECASE)

    @staticmethod
    @functools.lru_cache(maxsize=2048)
    def is_dual_serial_category(category_name: str) -> bool:
        """
        Determines if a category requires dual-serial tracking (Indoor Unit + Outdoor Unit).
        Rules per user specifications:
          1. GENERAL, O-GENERAL, GENERAL (TALLY 2), etc.
          2. AC FORMENTY, FOREMENTY AC, FORMENTY / FMTY variations
          3. Starting with AC (e.g. "AC INVERTER", "AC SPLIT", "AC (TALLY 2)", "AC-SPLIT")
          4. Ending in AC (e.g. "SPLIT AC", "INVERTER AC", "VOLTAS AC", "DAIKIN AC")
          5. Standalone token AC anywhere in category name
          6. AIR CONDITION, AIR CONDITIONER, AIR CONDITIONING (or hyphenated)
          7. Additional findings: "SPLIT", "CASSETTE", "DUCTABLE", "VRF", "VRV", "HVAC", "MULTI SPLIT"
        Excludes:
          - Accessories/spares (STAND, STABILIZER, REMOTE, BRACKET, PIPE, DRAIN, COVER, TROLLEY, ACCESSORY, BLENDER)
        """
        if not category_name:
            return False
        cat = category_name.strip().upper()

        # Non-machine accessories / spares / TV exclusion
        exclusions = (
            "STAND", "STABILIZER", "REMOTE", "BRACKET", "PIPE", "DRAIN",
            "COVER", "ACCESSORY", "TROLLEY", "COPPER TUBE", "BLENDER", "PARTS", "LED", "TV",
            "APPLIANCE", "APPLIANCES"
        )
        if any(ex in cat for ex in exclusions):
            return False

        # 1. GENERAL / O-GENERAL
        if "GENERAL" in cat:
            return True

        # 2. AC FORMENTY / FOREMENTY AC: NOT formenty alone, only if AC is at beginning or at the end
        if any(f in cat for f in ("FORMENTY", "FOREMENTY", "FMTY", "FORMNTY")):
            is_ac_at_beginning = bool(TallySyncService._RE_AC_START.search(cat) or cat.startswith("AC"))
            is_ac_at_end = bool(TallySyncService._RE_AC_END.search(cat) or cat.endswith(" AC") or cat.endswith("-AC"))
            if is_ac_at_beginning or is_ac_at_end:
                return True
            # Formenty alone or non-AC formenty (e.g. LED FORMENTY) is NOT dual series
            return False

        # 3. Starting with AC (e.g. "AC INVERTER", "AC SPLIT", "AC (TALLY 2)", "AC-SPLIT")
        if TallySyncService._RE_AC_START.search(cat) or cat == "AC":
            return True

        # 4. Ending in AC (e.g. "SPLIT AC", "INVERTER AC", "WINDOW AC", "VOLTAS AC")
        if TallySyncService._RE_AC_END.search(cat) or cat.endswith(" AC") or cat == "AC":
            return True

        # 5. Standalone token AC anywhere in category name
        if TallySyncService._RE_AC_WORD.search(cat):
            return True

        # 6. AIR CONDITION / AIR CONDITIONER / AIR CONDITIONING
        if any(t in cat for t in ("AIR CONDITION", "AIR-CONDITION", "AIRCONDITION")):
            return True

        # 7. Additional dual air conditioning categories
        additional_ac = (
            "SPLIT", "CASSETTE", "DUCTABLE", "VRF", "VRV", "HVAC", "MULTI SPLIT", "CARRIER AC"
        )
        if any(t in cat for t in additional_ac):
            return True

        return False

    _NON_DUAL_MASTER_ITEM_EXCLUSIONS = (
        "COOLER", "AIR COOLER", "WATER COOLER", "DESERT COOLER",
        "CHILLER", "FREEZER", "DEEP FREEZER", "CHEST FREEZER", "VISI COOLER", "SHOWCASE",
        "REFRIGERATOR", "REF ", "REF/", "FRIDGE",
        "WASHING", "WM ", "W/M", "DRYER",
        "TV", "SMART TV", "LED", "OLED", "QLED", "MONITOR",
        "FAN", "GEYSER", "HEATER", "DISPENSER", "PURIFIER", "MICROWAVE", "OVEN",
        "STAND", "TROLLEY", "PIPE", "TUBE", "BLENDER", "CUTTER", "GEAR", "JAR",
        "STABILIZER", "REMOTE", "BRACKET", "DRAIN", "COVER", "ACCESSORY", "COPPER TUBE",
        "ZAROOKY", "BOARD", "MOTOR", "PCB", "VALVE", "CONNECTOR", "KIT", "PANEL",
        "GROMMET", "SAMPLE", "DUMMY", "CROWNER", "VIDEOPLAYER", "STDS", "COMP",
        "VACUUM", "VACUM", "COOKWARE", "HOOD", "SMOKE",
        "IDU", "ODU", "INDOOR", "OUTDOOR",
    )
    _NON_DUAL_MASTER_CAT_EXCLUSIONS = (
        "STAND", "STABILIZER", "REMOTE", "BRACKET", "PIPE", "DRAIN", "COVER",
        "ACCESSORY", "TROLLEY", "BLENDER", "PARTS", "LED", "TV", "APPLIANCE",
        "CAC", "VRF", "MRV", "C-M", "H-M", "COO", "GIFT", "VACCUM", "VACUUM", "REF",
    )

    @staticmethod
    def is_dual_serial_ac_model(item_name: str, model_code: str = "", cat_name: str = "") -> bool:
        """
        Detects AC / AIR CONDITION combinations on an item or model number when syncing
        masters from Tally, while preserving exclusions for parts, accessories, non-AC
        appliances, and commercial single-unit CAC/VRF IDU/ODU categories.
        """
        cat_u = (cat_name or "").strip().upper()
        if any(ex in cat_u for ex in TallySyncService._NON_DUAL_MASTER_CAT_EXCLUSIONS):
            return False

        for val in (item_name, model_code):
            u = (val or "").strip().upper()
            if not u:
                continue
            if any(ex in u for ex in TallySyncService._NON_DUAL_MASTER_ITEM_EXCLUSIONS):
                continue
            if any(f in u for f in ("FORMENTY", "FOREMENTY", "FMTY", "FORMNTY")):
                is_ac_at_edge = bool(
                    TallySyncService._RE_AC_START.search(u)
                    or TallySyncService._RE_AC_END.search(u)
                    or u.startswith("AC")
                    or u.endswith(" AC")
                    or u.endswith("-AC")
                )
                if not is_ac_at_edge:
                    continue
            if any(t in u for t in ("AIR CONDITION", "AIR-CONDITION", "AIRCONDITION")):
                return True
            if TallySyncService._RE_AC_ANY_COMBO.search(u):
                return True
        return False

    @staticmethod
    @functools.lru_cache(maxsize=2048)
    def is_dual_serial_model(item_name: str, cat_name: str = "") -> bool:
        """
        Identifies whether a billed product / inventory item model is dual-series
        (Indoor Unit + Outdoor Unit split AC pairs) by matching model naming patterns
        and category context.
        """
        name_u = (item_name or "").strip().upper()
        cat_u = (cat_name or "").strip().upper()

        # 1. Strict non-dual exclusions: appliances, single-unit coolers/freezers, TVs, hardware, accessories.
        # Even if grouped under an AC category (like AC FORMENTY, GENERAL, etc.), these are SINGLE UNIT products!
        non_dual_appliances_and_parts = (
            "COOLER", "AIR COOLER", "WATER COOLER", "DESERT COOLER",
            "CHILLER", "FREEZER", "DEEP FREEZER", "CHEST FREEZER", "VISI COOLER", "SHOWCASE",
            "REFRIGERATOR", "REF ", "REF/", "FRIDGE",
            "WASHING", "WM ", "W/M", "DRYER",
            "TV", "SMART TV", "LED", "OLED", "QLED", "MONITOR",
            "FAN", "GEYSER", "HEATER", "DISPENSER", "PURIFIER", "MICROWAVE", "OVEN",
            "STAND", "TROLLEY", "PIPE", "TUBE", "BLENDER", "CUTTER", "GEAR", "JAR",
            "STABILIZER", "REMOTE", "BRACKET", "DRAIN", "COVER", "ACCESSORY", "COPPER TUBE",
            "ZAROOKY", "BOARD", "MOTOR", "PCB"
        )
        if any(neg in name_u for neg in non_dual_appliances_and_parts):
            return False
        if any(neg in cat_u for neg in non_dual_appliances_and_parts):
            return False

        # 2. If category is explicitly a dual-serial AC category (e.g. AC FORMENTY, GENERAL, AIR CONDITIONER):
        # Remaining items under this category are split AC machine units (dual serial).
        if cat_u and TallySyncService.is_dual_serial_category(cat_u):
            return True

        # When a new model is added in Tally and not yet pulled to GA Stock (category empty or default),
        # evaluate item / model name against the dual series rules:
        if "GENERAL" in name_u or "O-GENERAL" in name_u or "OGENERAL" in name_u:
            return True
        if any(f in name_u for f in ("FORMENTY", "FOREMENTY", "FMTY", "FORMNTY")):
            is_ac_at_beginning = bool(TallySyncService._RE_AC_START.search(name_u) or name_u.startswith("AC"))
            is_ac_at_end = bool(TallySyncService._RE_AC_END.search(name_u) or name_u.endswith(" AC") or name_u.endswith("-AC"))
            if is_ac_at_beginning or is_ac_at_end:
                return True
            return False
        if TallySyncService._RE_AC_START.search(name_u) or TallySyncService._RE_AC_END.search(name_u):
            return True
        if any(t in name_u for t in ("AIR CONDITION", "AIR-CONDITION", "AIRCONDITION")):
            return True
        if TallySyncService._RE_GENERAL_PREFIX.search(name_u):
            return True
        if TallySyncService._RE_FM_SERIES.search(name_u):
            return True
        if TallySyncService._RE_SAC_WORD.search(name_u):
            return True
        if TallySyncService._RE_MODEL_PREFIX.search(name_u):
            return True
        if "CARRIER" in name_u and any(k in name_u for k in ("AC", "INV", "TON", "INDUS", "GXI", "SPLIT", "ALPHA", "HYBRIDJET", "3*", "5*")):
            return True
        if any(k in name_u for k in ("INV AC", "INVERTER AC", "SPLIT AC", "SPLIT", "CASSETTE", "INDOOR", "OUTDOOR", "OUT DOOR", "IN DOOR", "IDU", "ODU")):
            return True
        if TallySyncService._RE_AC_ANY_COMBO.search(name_u):
            return True

        return False

    @staticmethod
    def parse_host_entry(entry: str, default_port: int = 9000) -> Optional[Tuple[str, int, Optional[str]]]:
        raw = (entry or "").strip()
        if not raw or raw.startswith("#"):
            return None
        if raw.startswith("http://") or raw.startswith("https://"):
            from urllib.parse import urlparse
            parsed = urlparse(raw)
            host = parsed.hostname or "localhost"
            port = parsed.port or default_port
            return (host, port, raw.rstrip("/"))
        if ":" in raw:
            host_part, port_part = raw.rsplit(":", 1)
            host = host_part.strip()
            if not host or host.startswith("#"):
                return None
            try:
                port = int(port_part.strip())
            except ValueError:
                port = default_port
            return (host, port, None)
        return (raw, default_port, None)

    @classmethod
    def get_configured_endpoints(cls, cfg: Optional[TallyConfig] = None) -> List[Tuple[str, int, Optional[str]]]:
        """
        Builds ordered, deduplicated list of (host, port, tally_url) endpoints
        from TALLY_HOSTS (.env) and the active TallyConfig row.
        """
        endpoints: List[Tuple[str, int, Optional[str]]] = []
        seen: set[Tuple[str, int, str]] = set()

        def _add(ep: Optional[Tuple[str, int, Optional[str]]]) -> None:
            if not ep:
                return
            h, p, u = ep
            h_clean = (h or "").strip()
            u_clean = (u or "").strip()
            if (not h_clean and not u_clean) or h_clean.startswith("#") or u_clean.startswith("#"):
                return
            key = (h_clean.lower(), int(p), u_clean.lower())
            if key not in seen:
                seen.add(key)
                endpoints.append((h_clean, int(p), u))

        raw_hosts = getattr(settings, "tally_hosts", None) or ""
        if raw_hosts.strip():
            for part in raw_hosts.split(","):
                _add(cls.parse_host_entry(part, default_port=settings.tally_port or 9000))

        if not endpoints:
            if cfg and (cfg.tally_url or (cfg.host or "").strip().lower() not in ("localhost", "127.0.0.1", "")):
                _add((cfg.host, cfg.port, cfg.tally_url))
            elif getattr(settings, "tally_host", None) and settings.tally_host not in ("localhost", "127.0.0.1", ""):
                _add((settings.tally_host, settings.tally_port, None))
            elif cls._discovered_endpoints:
                for dep in cls._discovered_endpoints:
                    _add(dep)
            else:
                _add((settings.tally_host or "localhost", settings.tally_port or 9000, None))

        return endpoints

    @staticmethod
    async def get_or_create_config(db: AsyncSession) -> TallyConfig:
        res = await db.execute(select(TallyConfig).order_by(TallyConfig.created_at.asc()).limit(1))
        cfg = res.scalar_one_or_none()
        parsed_multi = []
        if getattr(settings, "tally_hosts", None):
            for part in settings.tally_hosts.split(","):
                ep = TallySyncService.parse_host_entry(part, default_port=settings.tally_port or 9000)
                if ep:
                    parsed_multi.append(ep)

        default_host = parsed_multi[0][0] if (settings.tally_host in ("localhost", "127.0.0.1") and parsed_multi) else settings.tally_host
        default_port = parsed_multi[0][1] if (settings.tally_host in ("localhost", "127.0.0.1") and parsed_multi) else settings.tally_port

        if not cfg:
            cfg = TallyConfig(
                host=default_host,
                port=default_port,
                company_name=settings.tally_company_name,
                is_enabled=True,
                auto_sync=settings.tally_auto_sync,
                sync_interval_minutes=settings.tally_sync_interval_minutes,
                last_alter_id=0,
                agent_token=settings.tally_agent_token or secrets.token_urlsafe(32),
            )
            db.add(cfg)
            await db.commit()
            await db.refresh(cfg)
        else:
            changed = False
            if settings.tally_agent_token and cfg.agent_token != settings.tally_agent_token:
                cfg.agent_token = settings.tally_agent_token
                changed = True
            elif not cfg.agent_token:
                cfg.agent_token = secrets.token_urlsafe(32)
                changed = True
            # If settings explicitly configured in .env and config is different
            if settings.tally_host and settings.tally_host != "localhost" and cfg.host != settings.tally_host:
                cfg.host = settings.tally_host
                changed = True
            elif cfg.host in ("localhost", "127.0.0.1") and parsed_multi:
                cfg.host = parsed_multi[0][0]
                cfg.port = parsed_multi[0][1]
                changed = True
            if settings.tally_company_name and not cfg.company_name:
                cfg.company_name = settings.tally_company_name
                changed = True
            if changed:
                await db.commit()
                await db.refresh(cfg)
        return cfg

    @classmethod
    async def cancel_outward_batches_for_bill(
        cls, db: AsyncSession, bill_number: Optional[str]
    ) -> int:
        """
        Marks OutwardBatch and OutwardLines as cancelled when a bill is cancelled in Tally.
        STRICT USER CONSTRAINT:
        Do NOT change SerialNumber status or product stock!
        Godown staff must physically receive and scan the models as Return in Inward.
        """
        if not bill_number or not bill_number.strip():
            return 0

        clean_b = bill_number.strip()
        clean_b_lower = clean_b.lower()

        res = await db.execute(
            select(OutwardBatch).where(
                func.lower(func.trim(OutwardBatch.bill_number)) == clean_b_lower,
                OutwardBatch.is_cancelled == False,
            )
        )
        active_batches = res.scalars().all()
        if not active_batches:
            return 0

        now = datetime.now()
        batch_ids = [b.id for b in active_batches]
        for b in active_batches:
            b.is_cancelled = True
            b.cancelled_at = now
            b.cancel_reason = "Cancelled in TallyPrime"

        lines_res = await db.execute(
            select(OutwardLine).where(
                OutwardLine.batch_id.in_(batch_ids),
                OutwardLine.is_cancelled == False,
            )
        )
        for l in lines_res.scalars().all():
            l.is_cancelled = True

        try:
            await ws_manager.broadcast("stock_updated", {
                "type": "bill_cancelled",
                "bill_number": clean_b,
                "voucher_number": clean_b,
                "reason": "Cancelled in TallyPrime",
            })
            await ws_manager.broadcast("tally_bill_cancelled", {
                "bill_number": clean_b,
                "voucher_number": clean_b,
                "reason": "Cancelled in TallyPrime",
            })
        except Exception as e:
            logger.warning(f"Could not broadcast bill_cancelled event: {e}")

        logger.info(f"Successfully marked {len(active_batches)} outward batch(es) for Bill '{clean_b}' as cancelled.")
        return len(active_batches)

    @classmethod
    async def process_vouchers(
        cls,
        db: AsyncSession,
        voucher_dicts: List[Dict[str, Any]],
        company_name: Optional[str] = None,
    ) -> Tuple[int, int, int]:
        """
        Inserts or updates Tally vouchers and items atomically inside a database transaction.
        Returns: (created_count, updated_count, cancelled_count)
        """
        if not voucher_dicts:
            return 0, 0, 0

        # Pre-load all GA STOCK products for item auto-matching
        prod_res = await db.execute(select(Product))
        all_products = prod_res.scalars().all()
        prod_lookup_by_name = {p.name.strip().lower(): p.id for p in all_products}
        prod_lookup_by_model = {p.model.strip().lower(): p.id for p in all_products}
        prod_by_id = {p.id: p for p in all_products}
        merged_by_guid, merged_by_name, merged_by_model = await cls._load_merged_product_aliases(db, prod_by_id)

        is_tally_2 = bool(company_name and "2025-26" in company_name)
        cat_res = await db.execute(select(Category))
        all_cats = cat_res.scalars().all()
        cat_map = {c.name.strip().lower(): c for c in all_cats}

        default_cat_name = "General (Tally 2)" if is_tally_2 and "general (tally 2)" in cat_map else "General"
        default_cat = cat_map.get(default_cat_name.lower())
        if not default_cat:
            default_cat = cat_map.get("general")
        if not default_cat and all_cats:
            default_cat = all_cats[0]
        if not default_cat:
            default_cat = Category(name="General", has_dual_serial=True, is_active=True, source="TALLY")
            db.add(default_cat)
            await db.flush()

        # Non-dual fallback category for appliances, TVs, parts
        default_non_dual_cat = next(
            (c for c in all_cats if c.is_active and not c.has_dual_serial and not cls.is_dual_serial_category(c.name) and "stand" not in c.name.lower()),
            None
        )
        if not default_non_dual_cat:
            default_non_dual_cat = Category(name="General Appliances", has_dual_serial=False, is_active=True, source="TALLY")
            db.add(default_non_dual_cat)
            await db.flush()
            cat_map[default_non_dual_cat.name.lower()] = default_non_dual_cat
            all_cats.append(default_non_dual_cat)

        async def _resolve_target_cat(itm: Dict[str, Any], clean_brand: str) -> Category:
            raw_cat_name = (itm.get("category_name") or "").strip()
            target_cat = None

            if raw_cat_name:
                raw_cat_lower = raw_cat_name.lower()
                norm_cat_lower = " ".join(raw_cat_lower.split())
                target_cat = cat_map.get(raw_cat_lower) or cat_map.get(norm_cat_lower)
                if not target_cat:
                    for c_key, c_val in cat_map.items():
                        if " ".join(c_key.split()) == norm_cat_lower:
                            target_cat = c_val
                            break
                if not target_cat:
                    # Category exists in Tally but not yet in GA STOCK!
                    is_cat_dual = cls.is_dual_serial_category(raw_cat_name)
                    target_cat = Category(
                        name=raw_cat_name,
                        has_dual_serial=is_cat_dual,
                        is_active=True,
                        source="TALLY",
                    )
                    db.add(target_cat)
                    await db.flush()
                    cat_map[raw_cat_lower] = target_cat
                    cat_map[norm_cat_lower] = target_cat
                    all_cats.append(target_cat)

            if not target_cat:
                brand_upper = clean_brand.upper()
                if is_tally_2 and f"{brand_upper.lower()} (tally 2)" in cat_map:
                    target_cat = cat_map[f"{brand_upper.lower()} (tally 2)"]
                elif brand_upper.lower() in cat_map:
                    target_cat = cat_map[brand_upper.lower()]

            if not target_cat:
                is_item_dual = cls.is_dual_serial_model(itm["item_name"], raw_cat_name)
                target_cat = default_cat if is_item_dual else default_non_dual_cat
            else:
                # If target_cat is dual serial, but item is clearly a non-dual appliance (e.g. TV, LED, Blender, Washing Machine),
                # force assignment to non-dual category!
                is_item_dual = cls.is_dual_serial_model(itm["item_name"], target_cat.name)
                if not is_item_dual and (target_cat.has_dual_serial or cls.is_dual_serial_category(target_cat.name)):
                    target_cat = default_non_dual_cat

            return target_cat

        created = 0
        updated = 0
        cancelled = 0
        new_vouchers_to_broadcast = []

        # Bulk-preload already-dispatched bill numbers and already-fetched vouchers
        # so already-fetched or dispatched bills are strictly skipped without extra DB work.
        dispatched_res = await db.execute(
            select(func.lower(func.trim(OutwardBatch.bill_number))).where(
                OutwardBatch.bill_number.is_not(None),
                OutwardBatch.is_cancelled == False,
            )
        )
        dispatched_bill_nums = {b for (b,) in dispatched_res.all() if b}

        incoming_guids = {v.get("guid") for v in voucher_dicts if v.get("guid")}
        incoming_vnums = {
            (v.get("voucher_number") or "").strip().lower()
            for v in voucher_dicts
            if v.get("voucher_number")
        }

        existing_by_guid: Dict[str, TallySalesVoucher] = {}
        existing_by_vnum_date: Dict[Tuple[str, Any], TallySalesVoucher] = {}
        if incoming_guids or incoming_vnums:
            conds = []
            if incoming_guids:
                conds.append(TallySalesVoucher.guid.in_(incoming_guids))
            if incoming_vnums:
                conds.append(func.lower(func.trim(TallySalesVoucher.voucher_number)).in_(incoming_vnums))
            ex_res = await db.execute(select(TallySalesVoucher).where(or_(*conds)))
            for ex in ex_res.scalars().all():
                if ex.guid:
                    existing_by_guid[ex.guid] = ex
                if ex.voucher_number:
                    existing_by_vnum_date[(ex.voucher_number.strip().lower(), ex.voucher_date)] = ex

        for v_data in voucher_dicts:
            guid = v_data["guid"]
            alter_id = v_data.get("alter_id")
            master_id = v_data.get("master_id")
            is_cancelled = v_data.get("is_cancelled", False)
            is_deleted = v_data.get("is_deleted", False)

            v_date = v_data.get("voucher_date") or v_data.get("date")
            if isinstance(v_date, str):
                v_date = parse_tally_date(v_date)

            vnum_norm = (v_data.get("voucher_number") or "").strip().lower()
            existing_vch = existing_by_guid.get(guid)
            if not existing_vch and vnum_norm and v_date is not None:
                existing_vch = existing_by_vnum_date.get((vnum_norm, v_date))

            # Always honor cancellations/deletions from Tally
            if is_cancelled or is_deleted:
                if existing_vch and not existing_vch.is_deleted:
                    await db.delete(existing_vch)
                cancelled += 1
                await cls.cancel_outward_batches_for_bill(db, v_data.get("voucher_number"))
                continue

            # Skip already-fetched bills (pending, processed, or user-deleted in GA STOCK)
            if existing_vch is not None:
                if alter_id is not None and (existing_vch.alter_id is None or alter_id > existing_vch.alter_id):
                    existing_vch.alter_id = alter_id
                if vnum_norm and vnum_norm in dispatched_bill_nums and not existing_vch.is_processed:
                    existing_vch.is_processed = True
                    existing_vch.processed_at = existing_vch.processed_at or datetime.now()
                continue

            # Skip bills already dispatched in GA STOCK (e.g. via manual outward / quick dispatch)
            if vnum_norm and vnum_norm in dispatched_bill_nums:
                continue

            # Auto-match or auto-create Shop for party_name so shop details are already prepared
            party_name_clean = v_data.get("party_name", "").strip()
            shop = None
            if party_name_clean:
                s_res = await db.execute(
                    select(Shop).where(func.lower(Shop.name) == func.lower(party_name_clean))
                )
                shop = s_res.scalar_one_or_none()
                city_val = v_data.get("state_name")
                if not city_val and v_data.get("address"):
                    city_val = v_data["address"].split(",")[0][:90].strip()

                party_gstin = v_data.get("party_gstin")

                # If voucher XML did not contain GSTIN, check if shop already has one in DB
                if not party_gstin and shop and shop.gstin:
                    party_gstin = shop.gstin
                    v_data["party_gstin"] = party_gstin

                # If STILL no GSTIN, search for sibling brand shops in DB
                if not party_gstin:
                    root_name = get_shop_root_name(party_name_clean)
                    if root_name:
                        rel_res = await db.execute(
                            select(Shop.gstin).where(
                                func.lower(Shop.name).like(f"{root_name.lower()}%"),
                                Shop.gstin.is_not(None),
                                func.length(Shop.gstin) == 15,
                            ).limit(1)
                        )
                        found_g = rel_res.scalar_one_or_none()
                        if found_g:
                            party_gstin = found_g
                            v_data["party_gstin"] = found_g
                            logger.info(f"[TallySync] Inherited GSTIN {found_g} for voucher {v_data.get('voucher_number')} from sibling brand shop for '{party_name_clean}'.")

                if not shop:
                    shop = Shop(
                        name=party_name_clean,
                        city=city_val or "Local",
                        address=v_data.get("address"),
                        state=v_data.get("state_name"),
                        gstin=party_gstin,
                        phone=v_data.get("phone"),
                        pincode=v_data.get("pincode"),
                        source="TALLY",
                        is_active=True,
                    )
                    db.add(shop)
                    await db.flush()
                    try:
                        await ws_manager.broadcast("shop_created", {
                            "id": str(shop.id),
                            "name": shop.name,
                            "city": shop.city,
                            "gstin": shop.gstin,
                            "address": shop.address,
                            "phone": shop.phone,
                            "is_active": True,
                        })
                    except Exception:
                        pass
                else:
                    # Enrich shop details from bill if missing
                    if not shop.gstin and party_gstin:
                        shop.gstin = party_gstin
                    if not shop.address and v_data.get("address"):
                        shop.address = v_data.get("address")
                    if not shop.state and v_data.get("state_name"):
                        shop.state = v_data.get("state_name")
                    if not shop.pincode and v_data.get("pincode"):
                        shop.pincode = v_data.get("pincode")
                    if not shop.phone and v_data.get("phone"):
                        shop.phone = v_data.get("phone")

            # Ensure voucher_date is python date object (already resolved above)
            if True:
                # Create new voucher
                new_vch = TallySalesVoucher(
                    guid=guid,
                    alter_id=alter_id,
                    master_id=master_id,
                    voucher_number=v_data["voucher_number"],
                    voucher_date=v_date,
                    voucher_type=v_data.get("voucher_type", "Sales"),
                    party_name=v_data["party_name"],
                    party_ledger_name=v_data.get("party_ledger_name"),
                    buyer_name=v_data.get("buyer_name"),
                    address=v_data.get("address"),
                    state_name=v_data.get("state_name"),
                    company_name=company_name or v_data.get("company_name"),
                    is_cancelled=False,
                    is_deleted=False,
                    is_processed=False,
                    notes=v_data.get("notes"),
                    raw_metadata=v_data.get("raw_metadata"),
                )

                for itm in v_data.get("items", []):
                    clean_brand, clean_model = extract_clean_brand_and_model(itm["item_name"])
                    item_name_clean = itm["item_name"].strip().lower()
                    clean_model_lower = clean_model.strip().lower()

                    matched_prod_id = (
                        prod_lookup_by_name.get(item_name_clean)
                        or prod_lookup_by_model.get(item_name_clean)
                        or prod_lookup_by_model.get(clean_model_lower)
                        or prod_lookup_by_name.get(clean_model_lower)
                    )
                    if not matched_prod_id:
                        merged_target = (
                            merged_by_name.get(item_name_clean)
                            or merged_by_model.get(item_name_clean)
                            or merged_by_model.get(clean_model_lower)
                            or merged_by_name.get(clean_model_lower)
                        )
                        if merged_target:
                            matched_prod_id = merged_target.id

                    if not matched_prod_id:
                        target_cat = await _resolve_target_cat(itm, clean_brand)

                        auto_p = Product(
                            name=itm["item_name"].strip(),
                            brand=clean_brand,
                            model=clean_model,
                            category_id=target_cat.id,
                            unit=itm.get("uom") or "piece",
                            serial_number_required=True,
                            is_active=True,
                            source="TALLY",
                        )
                        db.add(auto_p)
                        await db.flush()
                        matched_prod_id = auto_p.id
                        prod_lookup_by_name[item_name_clean] = matched_prod_id
                        prod_lookup_by_model[clean_model_lower] = matched_prod_id
                        prod_by_id[matched_prod_id] = auto_p

                    new_itm = TallyVoucherItem(
                        item_name=itm["item_name"],
                        item_code=itm.get("item_code"),
                        product_id=matched_prod_id,
                        quantity=itm["quantity"],
                        uom=itm.get("uom"),
                        raw_qty_text=itm.get("raw_qty_text"),
                        godown_name=itm.get("godown_name"),
                        batch_name=itm.get("batch_name"),
                        batch_details=itm.get("batch_details"),
                    )
                    new_vch.items.append(new_itm)

                db.add(new_vch)
                created += 1
                new_vouchers_to_broadcast.append((new_vch, str(shop.id) if shop else None))

        await db.commit()

        # Real-time WebSocket broadcast for newly detected vouchers so mobile scanners react instantly
        for vch, shop_id_str in new_vouchers_to_broadcast:
            try:
                vch_payload = {
                    "id": str(vch.id),
                    "guid": vch.guid,
                    "voucher_number": vch.voucher_number,
                    "voucher_date": vch.voucher_date.isoformat(),
                    "voucher_type": vch.voucher_type,
                    "party_name": vch.party_name,
                    "party_ledger_name": vch.party_ledger_name,
                    "buyer_name": vch.buyer_name,
                    "address": vch.address,
                    "state_name": vch.state_name,
                    "company_name": vch.company_name,
                    "shop_id": shop_id_str,
                    "vehicle_number": vch.vehicle_number,
                    "transporter_name": vch.transporter_name,
                    "delivery_note": vch.delivery_note,
                    "destination": vch.destination,
                    "is_cancelled": vch.is_cancelled,
                    "is_deleted": vch.is_deleted,
                    "is_processed": vch.is_processed,
                    "created_at": (vch.created_at or datetime.now().astimezone()).isoformat(),
                    "item_count": len(vch.items),
                    "total_quantity": sum(i.quantity for i in vch.items),
                    "godowns": list({i.godown_name for i in vch.items if i.godown_name}),
                    "items": [
                        {
                            "id": str(i.id),
                            "voucher_id": str(vch.id),
                            "item_name": i.item_name,
                            "item_code": i.item_code,
                            "product_id": str(i.product_id) if i.product_id else None,
                            "quantity": i.quantity,
                            "uom": i.uom,
                            "raw_qty_text": i.raw_qty_text,
                            "godown_name": i.godown_name,
                            "batch_name": i.batch_name,
                            "matched_product_name": prod_by_id[i.product_id].name if i.product_id in prod_by_id else None,
                            "matched_product_model": prod_by_id[i.product_id].model if i.product_id in prod_by_id else None,
                        }
                        for i in vch.items
                    ],
                }
                await ws_manager.broadcast("tally_bill_created", vch_payload)
                logger.info(f"[TallySync] Broadcasted tally_bill_created for '{vch.voucher_number}' ({vch.party_name})")
            except Exception as b_ex:
                logger.debug(f"[TallySync] WebSocket broadcast error: {b_ex}")

        return created, updated, cancelled

    @classmethod
    def is_instance_enabled(
        cls,
        ep_index: int,
        comp_name: Optional[str],
        total_endpoints: int,
        tally_settings: Dict[str, Any],
    ) -> bool:
        """
        Determines whether reading is enabled for an endpoint / company.
        If multiple Tally endpoints are configured (e.g. TALLY_HOSTS with 2 machines):
          - ep_index == 0 maps to Tally 1 (enable_tally_1)
          - ep_index >= 1 maps to Tally 2 (enable_tally_2)
        If only 1 endpoint is configured:
          - Uses company name heuristic (2025-26 -> enable_tally_2, else -> enable_tally_1)
        """
        if total_endpoints >= 2:
            if ep_index == 0:
                return bool(tally_settings.get("enable_tally_1", True))
            else:
                return bool(tally_settings.get("enable_tally_2", True))
        else:
            is_comp_tally_2 = bool(comp_name and ("2025-26" in comp_name or "tally 2" in comp_name.lower()))
            if is_comp_tally_2:
                return bool(tally_settings.get("enable_tally_2", True))
            else:
                return bool(tally_settings.get("enable_tally_1", True))

    @staticmethod
    async def _load_merged_product_aliases(
        db: AsyncSession,
        prod_by_id: Dict[uuid.UUID, Product],
    ) -> Tuple[Dict[str, Product], Dict[str, Product], Dict[str, Product]]:
        """
        Build lookup maps from deleted/merged source products -> live target Product
        using PRODUCT_MERGED audit entries (following multi-hop merge chains).
        Prevents Tally sync from re-creating models that were already merged & deleted.
        """
        res = await db.execute(
            select(AuditLog)
            .where(AuditLog.action == "PRODUCT_MERGED")
            .order_by(AuditLog.created_at.asc())
        )
        merge_logs = list(res.scalars().all())
        if not merge_logs:
            return {}, {}, {}

        parent_map: Dict[str, uuid.UUID] = {}
        for log in merge_logs:
            det = log.details or {}
            src_id = str(det.get("source_product_id") or "").strip()
            tgt_raw = det.get("target_product_id") or log.entity_id
            if not src_id or not tgt_raw:
                continue
            try:
                parent_map[src_id] = uuid.UUID(str(tgt_raw))
            except Exception:
                continue

        def _resolve_live_target(raw_target: Any) -> Optional[Product]:
            try:
                cur_uuid = uuid.UUID(str(raw_target))
            except Exception:
                return None
            seen: set[str] = set()
            while cur_uuid not in prod_by_id:
                cur_str = str(cur_uuid)
                if cur_str in seen or cur_str not in parent_map:
                    return None
                seen.add(cur_str)
                cur_uuid = parent_map[cur_str]
            return prod_by_id.get(cur_uuid)

        merged_by_guid: Dict[str, Product] = {}
        merged_by_name: Dict[str, Product] = {}
        merged_by_model: Dict[str, Product] = {}

        for log in merge_logs:
            det = log.details or {}
            tgt_prod = _resolve_live_target(det.get("target_product_id") or log.entity_id)
            if not tgt_prod:
                continue
            src_guid = (det.get("source_tally_guid") or "").strip()
            src_part = (det.get("source_tally_part_number") or "").strip().lower()
            src_name = (det.get("source_name") or "").strip().lower()
            src_model = (det.get("source_model") or "").strip().lower()
            src_brand = (det.get("source_brand") or "").strip().lower()

            if src_guid:
                merged_by_guid[src_guid] = tgt_prod
            if src_name:
                merged_by_name[src_name] = tgt_prod
            if src_model:
                merged_by_model[src_model] = tgt_prod
            if src_part:
                merged_by_model.setdefault(src_part, tgt_prod)
            if src_brand and src_model:
                merged_by_name.setdefault(f"{src_brand} {src_model}", tgt_prod)

        return merged_by_guid, merged_by_name, merged_by_model

    @classmethod
    async def _upsert_parsed_stock_items(
        cls,
        db: AsyncSession,
        stock_items: List[Dict[str, Any]],
        all_cats: List[Category],
        active_default_cat: Category,
        *,
        is_tally_2: bool,
        update_existing: bool,
        auto_create_missing_groups: bool,
    ) -> Tuple[int, int, set[uuid.UUID], List[Tuple[Product, Category]], List[Category]]:
        """
        Shared stock-item upsert used by both manual Pull Masters and incremental AlterID sync.
        Respects category-based dual rules, AC / AIR CONDITION model promotion, and manual overrides.
        """
        cat_map = {c.name.strip().lower(): c for c in all_cats if c.name}
        cat_by_id = {c.id: c for c in all_cats}
        created_cats: List[Category] = []
        created_prods: List[Tuple[Product, Category]] = []
        synced_product_ids: set[uuid.UUID] = set()
        products_created = 0
        products_updated = 0

        async def _get_or_create_dual_counterpart(base_cat: Category) -> Category:
            if base_cat.has_dual_serial:
                return base_cat
            base_name = base_cat.name.strip()
            dual_name = "General" if base_name.lower() == "general appliances" else f"{base_name[:90]} (Dual)"
            existing_dual = cat_map.get(dual_name.lower())
            if existing_dual and existing_dual.has_dual_serial:
                if not existing_dual.is_active:
                    existing_dual.is_active = True
                return existing_dual
            alt_dual = Category(
                name=dual_name[:100],
                has_dual_serial=True,
                is_active=True,
                source="SYSTEM",
            )
            db.add(alt_dual)
            await db.flush()
            cat_map[alt_dual.name.strip().lower()] = alt_dual
            cat_by_id[alt_dual.id] = alt_dual
            all_cats.append(alt_dual)
            created_cats.append(alt_dual)
            return alt_dual

        all_existing_prods = list((await db.execute(select(Product))).scalars().all())
        prod_by_id: Dict[uuid.UUID, Product] = {p.id: p for p in all_existing_prods}
        prod_by_guid: Dict[str, Product] = {p.tally_guid: p for p in all_existing_prods if p.tally_guid}
        prod_by_name: Dict[str, Product] = {p.name.strip().lower(): p for p in all_existing_prods if p.name}
        prod_by_model: Dict[str, Product] = {p.model.strip().lower(): p for p in all_existing_prods if p.model}
        merged_by_guid, merged_by_name, merged_by_model = await cls._load_merged_product_aliases(db, prod_by_id)

        prods_with_serials: set[uuid.UUID] = set()
        if update_existing:
            serials_res = await db.execute(select(distinct(SerialNumber.product_id)))
            prods_with_serials = set(serials_res.scalars().all())

        for si in stock_items:
            item_name = si["name"].strip()
            parent_group = si.get("parent_group")
            matched_cat = None
            if parent_group:
                pg_raw = parent_group.strip()
                pg_clean = pg_raw.lower()
                if is_tally_2:
                    matched_cat = cat_map.get(f"{pg_clean} (tally 2)")
                if not matched_cat:
                    matched_cat = cat_map.get(pg_clean)
                if not matched_cat and auto_create_missing_groups:
                    target_grp_name = (
                        f"{pg_raw} (Tally 2)"
                        if is_tally_2 and pg_clean in ("ac", "general", "refrigerator")
                        else pg_raw
                    )
                    matched_cat = cat_map.get(target_grp_name.lower())
                    if not matched_cat:
                        matched_cat = Category(
                            name=target_grp_name[:100],
                            has_dual_serial=cls.is_dual_serial_category(target_grp_name),
                            is_active=True,
                            source="TALLY",
                        )
                        db.add(matched_cat)
                        await db.flush()
                        cat_map[matched_cat.name.strip().lower()] = matched_cat
                        cat_by_id[matched_cat.id] = matched_cat
                        all_cats.append(matched_cat)
                        created_cats.append(matched_cat)
            if not matched_cat:
                matched_cat = active_default_cat

            brand, model_code = extract_clean_brand_and_model(item_name, parent_group)
            if si.get("part_number"):
                model_code = si["part_number"].strip()

            if matched_cat and not matched_cat.has_dual_serial:
                if cls.is_dual_serial_ac_model(item_name, model_code, matched_cat.name):
                    matched_cat = await _get_or_create_dual_counterpart(matched_cat)

            cat_name_lower = matched_cat.name.lower() if matched_cat else ""
            is_stand = "stand" in cat_name_lower or "stand" in item_name.lower()
            serial_req = not is_stand

            item_norm = item_name.lower()
            model_norm = model_code.lower() if model_code else ""
            guid = si.get("guid")

            existing_p = None
            is_merged_alias = False
            if guid and guid in prod_by_guid:
                existing_p = prod_by_guid[guid]
            elif item_norm in prod_by_name:
                existing_p = prod_by_name[item_norm]
            elif model_norm and model_norm in prod_by_model:
                existing_p = prod_by_model[model_norm]
            else:
                merged_target = (
                    (merged_by_guid.get(guid) if guid else None)
                    or merged_by_name.get(item_norm)
                    or (merged_by_model.get(model_norm) if model_norm else None)
                )
                if merged_target is not None:
                    existing_p = merged_target
                    is_merged_alias = True

            if is_merged_alias and existing_p:
                # Source Tally model was previously merged into existing_p: never re-create source or overwrite target's name/category
                if guid and not existing_p.tally_guid:
                    existing_p.tally_guid = guid
                    prod_by_guid[guid] = existing_p
                if si.get("part_number") and not existing_p.tally_part_number:
                    existing_p.tally_part_number = si["part_number"]
                synced_product_ids.add(existing_p.id)
            elif existing_p:
                if update_existing:
                    existing_p.name = item_name
                    existing_p.brand = brand
                    existing_p.model = model_code
                    if existing_p.id not in prods_with_serials:
                        curr_cat = cat_by_id.get(existing_p.category_id)
                        is_manual_override = bool(
                            curr_cat
                            and curr_cat.source == "SYSTEM"
                            and (
                                curr_cat.name.endswith(" (Dual)")
                                or curr_cat.name.endswith(" (Single)")
                                or curr_cat.name in ("General", "General Appliances")
                            )
                        )
                        if not is_manual_override:
                            existing_p.category_id = matched_cat.id
                    if guid:
                        existing_p.tally_guid = guid
                        prod_by_guid[guid] = existing_p
                    if si.get("part_number"):
                        existing_p.tally_part_number = si["part_number"]
                    existing_p.source = "TALLY"
                    prod_by_name[item_norm] = existing_p
                    if model_norm:
                        prod_by_model[model_norm] = existing_p
                    products_updated += 1
                else:
                    # Background incremental sync preserves existing model edits; only backfill missing Tally IDs
                    if guid and not existing_p.tally_guid:
                        existing_p.tally_guid = guid
                        prod_by_guid[guid] = existing_p
                    if si.get("part_number") and not existing_p.tally_part_number:
                        existing_p.tally_part_number = si["part_number"]
                synced_product_ids.add(existing_p.id)
            else:
                new_p = Product(
                    name=item_name,
                    brand=brand,
                    model=model_code,
                    category_id=matched_cat.id,
                    unit=si.get("unit") or "piece",
                    serial_number_required=serial_req,
                    description=si.get("description"),
                    opening_stock_qty=0,
                    current_stock_qty=0,
                    has_had_inward=False,
                    is_active=True,
                    tally_guid=guid,
                    tally_part_number=si.get("part_number"),
                    source="TALLY",
                )
                db.add(new_p)
                await db.flush()
                synced_product_ids.add(new_p.id)
                created_prods.append((new_p, matched_cat))
                if guid:
                    prod_by_guid[guid] = new_p
                prod_by_name[item_norm] = new_p
                if model_norm:
                    prod_by_model[model_norm] = new_p
                products_created += 1

        return products_created, products_updated, synced_product_ids, created_prods, created_cats

    @classmethod
    async def sync_new_stock_items_detailed(
        cls,
        db: AsyncSession,
        company_name: Optional[str] = None,
        force: bool = False,
    ) -> Tuple[int, List[Tuple[Product, Category]], bool]:
        """
        Ultra-lightweight incremental StockItem poll using $AlterID > last_item_alter_id.
        Returns (total_created, created_product_cat_pairs, tally_reachable).
        When force=True (Admin button click), runs even if background auto_sync is disabled.
        """
        cfg = await cls.get_or_create_config(db)
        tally_settings = cls.get_tally_settings()
        if not force:
            if not tally_settings.get("auto_sync", True) or not cfg.is_enabled or not cfg.auto_sync:
                return 0, [], False
            if not tally_settings.get("enable_tally_1", True) and not tally_settings.get("enable_tally_2", True):
                return 0, [], False

        endpoints = cls.get_configured_endpoints(cfg)
        probes = await cls._get_probe_results(endpoints, force_probe=force, timeout=3.0)
        reachable = [p for p in probes if p[3]]
        if not reachable:
            return 0, [], False

        cls._load_alter_cache()
        alter_cache_dirty = False
        pending_deltas: List[Tuple[str, List[Dict[str, Any]]]] = []
        total_eps = len(probes)

        for ep_idx, (ep_host, ep_port, ep_url, is_ok, _, ep_companies) in enumerate(probes):
            if total_eps >= 2:
                ep_flag_enabled = (
                    bool(tally_settings.get("enable_tally_1", True))
                    if ep_idx == 0
                    else bool(tally_settings.get("enable_tally_2", True))
                )
                if not ep_flag_enabled:
                    continue
            if not is_ok:
                continue

            base_url = TallyHttpClient.get_url(ep_host, ep_port, ep_url)
            if not force and time.time() < cls._endpoint_cooldown_until.get(base_url, 0.0):
                continue

            target_companies = cls._resolve_target_companies(ep_companies, company_name)
            if not target_companies:
                continue

            for comp in target_companies:
                if not cls.is_instance_enabled(ep_idx, comp, total_eps, tally_settings):
                    continue
                if not force and cls._is_archived_old_company(base_url, comp, ep_companies):
                    continue

                item_alter_key = f"stockitem|{base_url}|{comp or ''}"
                item_alter_id = cls._endpoint_alter_ids.get(item_alter_key)

                try:
                    if item_alter_id is None and not force:
                        seed_req = TallyXmlBuilder.build_max_stock_item_alter_id_request(company_name=comp)
                        seed_resp = await TallyHttpClient.post_xml(ep_host, ep_port, seed_req, ep_url, timeout=15.0)
                        if seed_resp:
                            seed_root = ET.fromstring(sanitize_tally_xml(seed_resp))
                            alters = [
                                int(el.text.strip())
                                for el in seed_root.iter("ALTERID")
                                if el.text and el.text.strip().isdigit()
                            ]
                            cls._endpoint_alter_ids[item_alter_key] = max(alters) if alters else 0
                            alter_cache_dirty = True
                        continue

                    req_si = TallyXmlBuilder.build_stock_items_request(company_name=comp, alter_id=item_alter_id)
                    resp_si = await TallyHttpClient.post_xml(ep_host, ep_port, req_si, ep_url, timeout=20.0)
                    if not resp_si:
                        continue

                    parsed_items = TallyXmlParser.parse_stock_items(resp_si)
                    delta = (
                        parsed_items
                        if item_alter_id is None
                        else [
                            it for it in parsed_items
                            if it.get("alter_id") is None or it["alter_id"] > item_alter_id
                        ]
                    )
                    max_seen = max(
                        (it["alter_id"] for it in parsed_items if it.get("alter_id") is not None),
                        default=item_alter_id or 0,
                    )
                    if item_alter_id is None or max_seen > item_alter_id:
                        cls._endpoint_alter_ids[item_alter_key] = max_seen
                        alter_cache_dirty = True

                    if delta:
                        pending_deltas.append((comp, delta))
                except Exception as e:
                    if isinstance(e, PermissionError):
                        cls._cached_probe_results = None
                    cooldown = cls._TIMEOUT_COOLDOWN_SEC if isinstance(e, httpx.TimeoutException) else cls._ENDPOINT_ERROR_COOLDOWN_SEC
                    cls._endpoint_cooldown_until[base_url] = time.time() + cooldown
                    logger.debug(f"[TallySync] Incremental StockItem poll skipped on {base_url} ({comp}): {e}")
                    break

        total_created = 0
        all_created_prods: List[Tuple[Product, Category]] = []
        all_created_cats: List[Category] = []

        if pending_deltas:
            all_cats = list((await db.execute(select(Category))).scalars().all())
            cat_map_tmp = {c.name.strip().lower(): c for c in all_cats if c.name}
            default_cat = cat_map_tmp.get("general")
            if not default_cat:
                default_cat = Category(name="General", has_dual_serial=True, is_active=True, source="TALLY")
                db.add(default_cat)
                await db.flush()
                all_cats.append(default_cat)
                all_created_cats.append(default_cat)

            for comp, delta in pending_deltas:
                is_t2 = bool(comp and ("2025-26" in comp or "tally 2" in comp.lower()))
                c_map = {c.name.strip().lower(): c for c in all_cats if c.name}
                active_def = c_map.get("general (tally 2)") if (is_t2 and "general (tally 2)" in c_map) else default_cat
                p_created, _, _, c_prods, c_cats = await cls._upsert_parsed_stock_items(
                    db=db,
                    stock_items=delta,
                    all_cats=all_cats,
                    active_default_cat=active_def,
                    is_tally_2=is_t2,
                    update_existing=False,
                    auto_create_missing_groups=True,
                )
                total_created += p_created
                all_created_prods.extend(c_prods)
                all_created_cats.extend(c_cats)

            await db.commit()

            for new_cat in all_created_cats:
                try:
                    await ws_manager.broadcast("category_created", {
                        "id": str(new_cat.id),
                        "name": new_cat.name,
                        "has_dual_serial": new_cat.has_dual_serial,
                        "is_active": new_cat.is_active,
                        "source": new_cat.source,
                        "product_count": 0,
                    })
                except Exception:
                    pass

            for new_p, p_cat in all_created_prods:
                try:
                    await ws_manager.broadcast("product_created", {
                        "id": str(new_p.id),
                        "name": new_p.name,
                        "brand": new_p.brand,
                        "model": new_p.model,
                        "category_id": str(p_cat.id),
                        "category_name": p_cat.name,
                        "has_dual_serial": bool(p_cat.has_dual_serial),
                        "current_stock_qty": new_p.current_stock_qty,
                        "opening_stock_qty": new_p.opening_stock_qty,
                        "unit": new_p.unit,
                        "is_active": new_p.is_active,
                        "source": new_p.source,
                    })
                except Exception:
                    pass

            if total_created > 0:
                try:
                    await ws_manager.broadcast("stock_updated", {"new_models": total_created})
                except Exception:
                    pass
                logger.info(
                    f"[TallySync] Auto-added {total_created} new model(s) from Tally: "
                    f"{', '.join(p.name for p, _ in all_created_prods[:5])}"
                )

        if alter_cache_dirty:
            cls._save_alter_cache()

        return total_created, all_created_prods, True

    @classmethod
    async def sync_new_stock_items_incremental(
        cls,
        db: AsyncSession,
        company_name: Optional[str] = None,
    ) -> int:
        """Background tick wrapper returning only the count of newly created Tally models."""
        total_created, _, _ = await cls.sync_new_stock_items_detailed(
            db=db,
            company_name=company_name,
            force=False,
        )
        return total_created

    @classmethod
    async def sync_masters_from_tally(
        cls,
        db: AsyncSession,
        company_name: Optional[str] = None,
        target_host: Optional[str] = None,
        target_port: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Syncs Stock Groups as Categories, Stock Items as Products, and Ledgers as Shops from Tally.
        Supports multiple Tally PCs configured in TALLY_HOSTS as well as explicit target_host.
        STRICTLY NON-FINANCIAL (no rates, prices, costs, or values).
        """
        cfg = await cls.get_or_create_config(db)

        if target_host:
            return await cls._sync_masters_single(
                db=db,
                cfg=cfg,
                sync_host=target_host,
                sync_port=target_port or cfg.port,
                sync_url=None,
                active_company=company_name,
            )

        tally_settings = cls.get_tally_settings()
        if not tally_settings.get("enable_tally_1", True) and not tally_settings.get("enable_tally_2", True):
            return {
                "status": "STOPPED",
                "message": "Reading is turned off for both Tally 1 and Tally 2 in Settings.",
                "categories_created": 0,
                "categories_updated": 0,
                "products_created": 0,
                "products_updated": 0,
                "shops_created": 0,
                "shops_updated": 0,
                "gstins_cross_filled": 0,
            }

        endpoints = cls.get_configured_endpoints(cfg)
        probes = await TallyHttpClient.probe_endpoints(
            endpoints,
            timeout=3.0,
            allow_unauthorized_retry=True,
        )
        reachable = [p for p in probes if p[3]]
        if not reachable:
            tried = ", ".join(TallyHttpClient.get_url(h, p, u) for h, p, u in endpoints)
            raise RuntimeError(f"All connection attempts failed (tried: {tried})")

        agg = {
            "status": "SUCCESS",
            "categories_created": 0,
            "categories_updated": 0,
            "products_created": 0,
            "products_updated": 0,
            "shops_created": 0,
            "shops_updated": 0,
            "gstins_cross_filled": 0,
        }

        all_synced_product_ids = set()
        any_company_attempted = False
        all_enabled_hosts_succeeded = True
        total_eps = len(probes)

        for ep_idx, (ep_host, ep_port, ep_url, is_ok, _, ep_companies) in enumerate(probes):
            if total_eps >= 2:
                ep_flag_enabled = bool(tally_settings.get("enable_tally_1", True)) if ep_idx == 0 else bool(tally_settings.get("enable_tally_2", True))
                if not ep_flag_enabled:
                    continue

            if not is_ok:
                all_enabled_hosts_succeeded = False
                continue

            target_companies = cls._resolve_target_companies(ep_companies, company_name)
            if not target_companies:
                all_enabled_hosts_succeeded = False
                continue

            enabled_comps = [
                comp for comp in target_companies
                if cls.is_instance_enabled(ep_idx, comp, total_eps, tally_settings)
            ]
            if not enabled_comps:
                continue

            for comp in enabled_comps:
                any_company_attempted = True
                res = await cls._sync_masters_single(
                    db=db,
                    cfg=cfg,
                    sync_host=ep_host,
                    sync_port=ep_port,
                    sync_url=ep_url,
                    active_company=comp,
                    run_cross_fill=False,
                )
                all_synced_product_ids.update(res.get("synced_product_ids", []))
                for k in (
                    "categories_created",
                    "categories_updated",
                    "products_created",
                    "products_updated",
                    "shops_created",
                    "shops_updated",
                ):
                    agg[k] += int(res.get(k, 0))

        if not any_company_attempted:
            raise RuntimeError(
                "TallyPrime is open, but no company is currently loaded or authorized. "
                "Please open and log into a company in TallyPrime first."
            )

        # Prune dead/historical Tally products not active in 2026 and with no GA STOCK activity
        if all_synced_product_ids and all_enabled_hosts_succeeded:
            try:
                used_pids = set()
                for model_cls in (SerialNumber, InwardBatch, OutwardBatch, OutwardLine, Return, TallyVoucherItem):
                    r = await db.execute(select(model_cls.product_id).where(model_cls.product_id.is_not(None)))
                    used_pids.update(r.scalars().all())

                del_res = await db.execute(
                    delete(Product).where(
                        Product.source == "TALLY",
                        Product.tally_guid.is_not(None),
                        Product.id.not_in(all_synced_product_ids),
                        Product.id.not_in(used_pids),
                    )
                )
                if del_res.rowcount > 0:
                    logger.info(f"[TallySync] Pruned {del_res.rowcount} obsolete historical products.")
                    await db.commit()

                # Also prune unreferenced empty Tally categories with 0 products
                del_cat_res = await db.execute(
                    delete(Category).where(
                        Category.source == "TALLY",
                        Category.tally_guid.is_not(None),
                        Category.id.not_in(select(distinct(Product.category_id))),
                    )
                )
                if del_cat_res.rowcount > 0:
                    logger.info(f"[TallySync] Pruned {del_cat_res.rowcount} empty categories.")
                    await db.commit()
            except Exception as pe:
                logger.debug(f"[TallySync] Pruning obsolete records failed: {pe}")

        agg["gstins_cross_filled"] = await cls.auto_fill_brand_gstins(db)
        try:
            await ws_manager.broadcast("stock_updated", {"bulk": True})
            await ws_manager.broadcast("category_updated", {"bulk": True})
            await ws_manager.broadcast("shop_updated", {"bulk": True})
        except Exception as we:
            logger.debug(f"[TallySync] WebSocket broadcast error: {we}")
        return agg

    @classmethod
    async def _sync_masters_single(
        cls,
        db: AsyncSession,
        cfg: TallyConfig,
        sync_host: str,
        sync_port: int,
        sync_url: Optional[str],
        active_company: Optional[str] = None,
        run_cross_fill: bool = True,
    ) -> Dict[str, Any]:
        """Single-endpoint / single-company master sync helper."""
        is_tally_2 = bool(active_company and ("2025-26" in active_company or "tally 2" in active_company.lower()))

        categories_created = 0
        categories_updated = 0
        products_created = 0
        products_updated = 0
        synced_product_ids = set()

        # Ensure default category exists
        def_res = await db.execute(select(Category).where(func.lower(Category.name) == "general"))
        default_cat = def_res.scalar_one_or_none()
        if not default_cat:
            default_cat = Category(name="General", has_dual_serial=True, is_active=True, source="TALLY")
            db.add(default_cat)
            await db.flush()

        # Pre-fetch existing categories for fast O(1) matching
        all_cats_res = await db.execute(select(Category))
        all_cats = list(all_cats_res.scalars().all())
        cat_by_guid: Dict[str, Category] = {c.tally_guid: c for c in all_cats if c.tally_guid}
        cat_by_name: Dict[str, Category] = {c.name.strip().lower(): c for c in all_cats if c.name}

        # 1. Fetch & Sync Stock Groups (Categories)
        try:
            req_sg = TallyXmlBuilder.build_stock_groups_request(company_name=active_company)
            resp_sg = await TallyHttpClient.post_xml(sync_host, sync_port, req_sg, sync_url, timeout=15.0)
            if resp_sg:
                stock_groups = TallyXmlParser.parse_stock_groups(resp_sg)
                for sg in stock_groups:
                    name_clean = sg["name"].strip()
                    sg_guid = sg.get("guid")

                    # 1. Match by guid first
                    existing_c = cat_by_guid.get(sg_guid) if sg_guid else None

                    # 2. If not matched by guid, determine target name and match
                    target_name = name_clean
                    if not existing_c:
                        if is_tally_2:
                            c_plain = cat_by_name.get(name_clean.lower())
                            if c_plain and (c_plain.tally_guid != sg_guid or name_clean.upper() in ("AC", "GENERAL", "REFRIGERATOR")):
                                target_name = f"{name_clean} (Tally 2)"
                        existing_c = cat_by_name.get(target_name.lower())

                    is_dual = cls.is_dual_serial_category(target_name)
                    if existing_c:
                        if sg_guid and not existing_c.tally_guid:
                            existing_c.tally_guid = sg_guid
                            cat_by_guid[sg_guid] = existing_c
                        if sg.get("parent"):
                            existing_c.tally_parent_group = sg["parent"]
                        existing_c.has_dual_serial = is_dual
                        existing_c.source = "TALLY"
                        categories_updated += 1
                    else:
                        new_c = Category(
                            name=target_name,
                            has_dual_serial=is_dual,
                            is_active=True,
                            tally_guid=sg_guid,
                            tally_parent_group=sg.get("parent"),
                            source="TALLY",
                        )
                        db.add(new_c)
                        if sg_guid:
                            cat_by_guid[sg_guid] = new_c
                        cat_by_name[target_name.lower()] = new_c
                        all_cats.append(new_c)
                        categories_created += 1
                await db.flush()
        except Exception as e:
            logger.error(f"[TallySync] Stock Groups fetch failed: {e}", exc_info=True)

        # Refresh map of categories & ensure General default exists
        cat_map = {c.name.strip().lower(): c for c in all_cats}
        cat_by_id = {c.id: c for c in all_cats}

        if is_tally_2 and "general (tally 2)" in cat_map:
            active_default_cat = cat_map["general (tally 2)"]
        else:
            active_default_cat = default_cat

        # 2. Fetch & Sync Stock Items (Products)
        try:
            req_si = TallyXmlBuilder.build_stock_items_request(company_name=active_company)
            resp_si = await TallyHttpClient.post_xml(sync_host, sync_port, req_si, sync_url, timeout=45.0)
            if resp_si:
                stock_items = TallyXmlParser.parse_stock_items(resp_si)
                p_created, p_updated, synced_ids, _, _ = await cls._upsert_parsed_stock_items(
                    db=db,
                    stock_items=stock_items,
                    all_cats=all_cats,
                    active_default_cat=active_default_cat,
                    is_tally_2=is_tally_2,
                    update_existing=True,
                    auto_create_missing_groups=False,
                )
                products_created += p_created
                products_updated += p_updated
                synced_product_ids.update(synced_ids)

                # Update incremental StockItem AlterID baseline so background ticks skip unchanged catalog
                max_item_alter = max(
                    (si["alter_id"] for si in stock_items if si.get("alter_id") is not None),
                    default=None,
                )
                if max_item_alter is not None:
                    base_url = TallyHttpClient.get_url(sync_host, sync_port, sync_url)
                    cls._load_alter_cache()
                    cls._endpoint_alter_ids[f"stockitem|{base_url}|{active_company or ''}"] = max_item_alter
                    cls._save_alter_cache()

                await db.commit()
        except Exception as e:
            logger.error(f"[TallySync] Stock Items fetch failed: {e}", exc_info=True)

        # 3. Fetch & Sync Ledgers (Shops / Sundry Debtors)
        shops_created = 0
        shops_updated = 0
        try:
            req_l = TallyXmlBuilder.build_ledgers_request(company_name=active_company)
            resp_l = await TallyHttpClient.post_xml(sync_host, sync_port, req_l, sync_url, timeout=20.0)
            if resp_l:
                ledgers = TallyXmlParser.parse_ledgers(resp_l)
                # Bulk pre-fetch existing shops
                all_existing_shops_res = await db.execute(select(Shop))
                all_existing_shops = list(all_existing_shops_res.scalars().all())
                shop_by_guid: Dict[str, Shop] = {s.tally_guid: s for s in all_existing_shops if s.tally_guid}
                shop_by_name: Dict[str, Shop] = {s.name.strip().lower(): s for s in all_existing_shops if s.name}

                for led in ledgers:
                    led_name = led["name"].strip()
                    parent_grp = (led.get("parent") or "").lower()
                    non_debtor_groups = {
                        "bank accounts", "bank od a/c", "cash-in-hand", "duties & taxes",
                        "sales accounts", "purchase accounts", "direct expenses", "indirect expenses",
                        "direct incomes", "indirect incomes", "sundry creditors", "loans (liability)",
                        "fixed assets", "capital account", "current liabilities", "provisions",
                        "stock-in-hand", "investments", "suspense a/c", "reserves & surplus",
                    }
                    if parent_grp in non_debtor_groups:
                        continue

                    led_norm = led_name.lower()
                    guid = led.get("guid")

                    existing_s = None
                    if guid and guid in shop_by_guid:
                        existing_s = shop_by_guid[guid]
                    elif led_norm in shop_by_name:
                        existing_s = shop_by_name[led_norm]

                    if existing_s:
                        if guid:
                            existing_s.tally_guid = guid
                            shop_by_guid[guid] = existing_s
                        if led.get("gstin"):
                            existing_s.gstin = led["gstin"]
                        if led.get("address"):
                            existing_s.address = led["address"]
                        if led.get("state"):
                            existing_s.state = led["state"]
                        if led.get("pincode"):
                            existing_s.pincode = led["pincode"]
                        if led.get("phone"):
                            existing_s.phone = led["phone"]
                        if led.get("contact_person"):
                            existing_s.contact_person = led["contact_person"]
                        if led.get("email"):
                            existing_s.email = led["email"]
                        existing_s.source = "TALLY"
                        shop_by_name[led_norm] = existing_s
                        shops_updated += 1
                    else:
                        new_s = Shop(
                            name=led_name,
                            city=led.get("state") or "Local",
                            phone=led.get("phone"),
                            gstin=led.get("gstin"),
                            address=led.get("address"),
                            state=led.get("state"),
                            pincode=led.get("pincode"),
                            contact_person=led.get("contact_person"),
                            email=led.get("email"),
                            tally_guid=guid,
                            source="TALLY",
                            is_active=True,
                        )
                        db.add(new_s)
                        if guid:
                            shop_by_guid[guid] = new_s
                        shop_by_name[led_norm] = new_s
                        shops_created += 1
                await db.commit()
        except Exception as e:
            logger.error(f"[TallySync] Ledgers fetch failed: {e}", exc_info=True)

        # Cross-fill GSTINs across brand-differentiated shops
        inherited_gstins = await cls.auto_fill_brand_gstins(db) if run_cross_fill else 0

        return {
            "status": "SUCCESS",
            "categories_created": categories_created,
            "categories_updated": categories_updated,
            "products_created": products_created,
            "products_updated": products_updated,
            "shops_created": shops_created,
            "shops_updated": shops_updated,
            "gstins_cross_filled": inherited_gstins,
            "synced_product_ids": synced_product_ids,
        }

    @classmethod
    async def auto_fill_brand_gstins(cls, db: AsyncSession) -> int:
        """
        Cross-fills missing GSTINs across brand-differentiated shops.
        E.g., if 'ABC ENTERPRISES (DAIKIN)' has a GSTIN, 'ABC ENTERPRISES - VOLTAS'
        will automatically inherit that GSTIN.
        """
        all_shops_res = await db.execute(select(Shop).where(Shop.is_active == True))
        all_shops = all_shops_res.scalars().all()

        root_gstin_map: Dict[str, str] = {}
        phone_gstin_map: Dict[str, str] = {}

        for s in all_shops:
            if s.gstin:
                g_extracted = extract_gstin(s.gstin)
                if g_extracted:
                    root = get_shop_root_name(s.name).lower()
                    if root and root not in root_gstin_map:
                        root_gstin_map[root] = g_extracted
                    if s.phone and len(s.phone.strip()) >= 8 and s.phone.strip() not in phone_gstin_map:
                        phone_gstin_map[s.phone.strip()] = g_extracted

        # Also inspect historical sales vouchers raw_metadata
        vch_res = await db.execute(
            select(TallySalesVoucher.party_name, TallySalesVoucher.raw_metadata).where(
                TallySalesVoucher.raw_metadata.is_not(None)
            )
        )
        for p_name, meta in vch_res.all():
            if isinstance(meta, dict) and p_name:
                v_g = extract_gstin(meta.get("party_gstin")) or extract_gstin(meta.get("buyer_gstin"))
                if v_g:
                    root = get_shop_root_name(p_name).lower()
                    if root and root not in root_gstin_map:
                        root_gstin_map[root] = v_g

        updated_count = 0
        for s in all_shops:
            if not s.gstin or not extract_gstin(s.gstin):
                root = get_shop_root_name(s.name).lower()
                matched_gst = root_gstin_map.get(root)
                if not matched_gst and s.phone:
                    matched_gst = phone_gstin_map.get(s.phone.strip())

                if matched_gst and matched_gst != s.gstin:
                    s.gstin = matched_gst
                    updated_count += 1
                    logger.info(f"[TallySync] Auto-filled GSTIN {matched_gst} for shop '{s.name}' from related brand shop '{root}'.")

        if updated_count > 0:
            await db.commit()
            try:
                await ws_manager.broadcast("shop_updated", {"bulk": True, "count": updated_count})
            except Exception:
                pass
            logger.info(f"[TallySync] Cross-filled GSTIN for {updated_count} brand-separated shop(s).")

        return updated_count

    @classmethod
    async def perform_sync(
        cls,
        db: AsyncSession,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        company_name: Optional[str] = None,
        force_full: bool = False,
        source: str = "DIRECT_HTTP",
        record_empty_history: bool = True,
        require_einvoice: bool = True,
    ) -> Optional[TallySyncHistory]:
        """
        Executes a synchronization run against all configured/reachable Tally HTTP endpoints.
        Extracts sales bills, stores non-financial vouchers, and updates sync state.
        """
        cfg = await cls.get_or_create_config(db)
        tally_settings = cls.get_tally_settings()
        if not tally_settings.get("auto_sync", True) or not cfg.is_enabled or not cfg.auto_sync:
            logger.info("[TallySync] All Tally reading is currently turned off in Settings.")
            return None
        if not tally_settings.get("enable_tally_1", True) and not tally_settings.get("enable_tally_2", True):
            logger.info("[TallySync] Both Tally 1 and Tally 2 reading are turned off in Settings.")
            return None

        active_company = company_name or cfg.company_name
        if active_company and (active_company.strip() == "0" or active_company.strip().isdigit()):
            active_company = None

        tally_settings = cls.get_tally_settings()
        if not tally_settings.get("enable_tally_1", True) and not tally_settings.get("enable_tally_2", True):
            return {
                "status": "STOPPED",
                "message": "Reading is turned off for both Tally 1 and Tally 2 in Settings.",
                "categories_created": 0,
                "categories_updated": 0,
                "products_created": 0,
                "products_updated": 0,
                "shops_created": 0,
                "shops_updated": 0,
                "gstins_cross_filled": 0,
            }

        endpoints = cls.get_configured_endpoints(cfg)
        cls._load_alter_cache()
        probe_results = await cls._get_probe_results(
            endpoints,
            force_probe=(record_empty_history or force_full),
            timeout=3.0,
        )
        reachable = [p for p in probe_results if p[3]]

        all_open_names: List[str] = []
        for _, _, _, _, _, ep_companies in reachable:
            for cname in cls._extract_open_company_names(ep_companies):
                if cname not in all_open_names:
                    all_open_names.append(cname)

        if not company_name and all_open_names and (not active_company or active_company not in all_open_names):
            old_comp = active_company
            active_company = all_open_names[0]
            cfg.company_name = active_company
            # Reset last_alter_id to what's in our DB for this new company to prevent cross-company AlterID contamination
            db_alter_lookup = await db.execute(
                select(func.max(TallySalesVoucher.alter_id)).where(TallySalesVoucher.company_name == active_company)
            )
            cfg.last_alter_id = db_alter_lookup.scalar() or 0
            try:
                await db.commit()
                logger.info(f"[TallySync] Updated active company from '{old_comp}' to open Tally company: '{active_company}' (AlterID: {cfg.last_alter_id})")
            except Exception as ce:
                await db.rollback()
                logger.debug(f"[TallySync] Could not update in-memory config: {ce}")
                cfg = await cls.get_or_create_config(db)
                cfg.company_name = active_company
                cfg.last_alter_id = 0
                try:
                    await db.commit()
                except Exception:
                    pass

        start_time = time.time()
        history: Optional[TallySyncHistory] = None
        if record_empty_history:
            history = TallySyncHistory(
                sync_source=source,
                company_name=active_company,
                status="IN_PROGRESS",
                started_at=datetime.now(),
                from_date=from_date.isoformat() if from_date else None,
                to_date=to_date.isoformat() if to_date else None,
                last_alter_id=None if force_full else cfg.last_alter_id,
            )
            db.add(history)
            await db.commit()
            await db.refresh(history)

        if not reachable:
            unauth_msgs = [
                p[4]
                for p in probe_results
                if TallyHttpClient.is_unauthorized_url(TallyHttpClient.get_url(p[0], p[1], p[2]))
            ]
            if unauth_msgs:
                err_msg = unauth_msgs[0]
                cfg.last_sync_status = "UNAUTHORIZED"
                cfg.last_sync_message = err_msg
                if record_empty_history:
                    logger.warning(f"[TallySync] {err_msg}")
            else:
                tried = ", ".join(TallyHttpClient.get_url(h, p, u) for h, p, u in endpoints)
                err_msg = f"All connection attempts failed (tried: {tried})"
                if record_empty_history:
                    logger.error(f"[TallySync] Failed: {err_msg}")
                else:
                    logger.debug(f"[TallySync] Tick connect status: {err_msg}")
                cfg.last_sync_status = "FAILED"
                cfg.last_sync_message = err_msg

            if history:
                history.status = "FAILED"
                history.completed_at = datetime.now()
                history.error_message = err_msg
                await db.commit()
                await db.refresh(history)
                return history
            await db.commit()
            return None

        if not all_open_names:
            wait_msg = (
                "TallyPrime is open, waiting for a company to be opened/logged in."
            )
            cfg.last_sync_status = "WAITING_COMPANY"
            cfg.last_sync_message = wait_msg
            if history:
                history.status = "FAILED"
                history.completed_at = datetime.now()
                history.error_message = wait_msg
                await db.commit()
                await db.refresh(history)
                return history
            await db.commit()
            return None

        try:
            fetched_count = 0
            created = 0
            updated = 0
            cancelled = 0
            is_single_target = len(reachable) == 1 and len(all_open_names) <= 1

            today = date.today()
            lookback_from_date = today - timedelta(days=10)
            fy_start_year = today.year if today.month >= 4 else today.year - 1
            fy_start_date = date(fy_start_year, 4, 1)
            eff_to_date = to_date or today

            # Unless force_full is explicitly requested, default sync range to last 10 days
            # to capture recent pending bills without pulling historical fiscal-year archives
            default_from_date = fy_start_date if force_full else lookback_from_date

            alter_cache_dirty = False
            for ep_idx, (ep_host, ep_port, ep_url, _, _, ep_companies) in enumerate(reachable):
                base_url = TallyHttpClient.get_url(ep_host, ep_port, ep_url)
                if not record_empty_history and not force_full:
                    cooldown_until = cls._endpoint_cooldown_until.get(base_url, 0.0)
                    if time.time() < cooldown_until:
                        continue

                target_companies = cls._resolve_target_companies(ep_companies, company_name)
                if not target_companies:
                    continue

                for comp in target_companies:
                    if not cls.is_instance_enabled(ep_idx, comp, len(reachable), tally_settings):
                        continue
                    if (
                        not force_full
                        and company_name is None
                        and from_date is None
                        and to_date is None
                        and cls._is_archived_old_company(base_url, comp, ep_companies)
                    ):
                        skip_key = f"{base_url}|{comp}"
                        if skip_key not in cls._skipped_archived_logged:
                            cls._skipped_archived_logged.add(skip_key)
                            logger.info(f"[TallySync] Skipping background poll for archived FY company '{comp}' to keep Tally fast.")
                        continue

                    alter_key = f"{base_url}|{comp or ''}"
                    today_reconcile_key = f"{alter_key}|{today.isoformat()}"
                    if alter_key in cls._endpoint_alter_ids and cls._endpoint_alter_ids[alter_key] >= 0:
                        cached_aid = cls._endpoint_alter_ids[alter_key]
                    else:
                        cached_aid = None

                    comp_default_from = default_from_date
                    if force_full or from_date is not None or to_date is not None:
                        alter_id = None
                    elif today_reconcile_key not in cls._startup_today_reconciled_keys:
                        # On first poll per (host, company, day) — reconcile today's bills only (or last 10 days if uncached)
                        cls._startup_today_reconciled_keys.add(today_reconcile_key)
                        alter_id = None
                        if cached_aid is not None:
                            comp_default_from = today
                    else:
                        if cached_aid is not None:
                            alter_id = cached_aid
                        elif len(endpoints) <= 1 and len(reachable) <= 1:
                            # Per-company DB fallback is only safe for a single Tally endpoint,
                            # since separate Tally PCs sharing a company name have independent AlterIDs
                            db_comp_alter_res = await db.execute(
                                select(func.max(TallySalesVoucher.alter_id)).where(TallySalesVoucher.company_name == comp)
                            )
                            db_comp_max = db_comp_alter_res.scalar()
                            if db_comp_max and db_comp_max > 0:
                                alter_id = int(db_comp_max)
                                cls._endpoint_alter_ids[alter_key] = alter_id
                                alter_cache_dirty = True
                            elif is_single_target and cfg.company_name == comp and cfg.last_alter_id > 0:
                                alter_id = cfg.last_alter_id
                            else:
                                alter_id = None
                        else:
                            alter_id = None

                    # Always date-scope background voucher polls to a narrow recent window (last 7 days)
                    # instead of scanning the entire financial year's vouchers on every poll.
                    # Manual sync (force_full=False -> 10 days, force_full=True -> Apr 1) covers older dates.
                    if force_full or from_date is not None or to_date is not None:
                        req_from_date = from_date or comp_default_from
                        req_to_date = eff_to_date
                    elif alter_id is not None and alter_id >= 0:
                        req_from_date = today - timedelta(days=7)
                        req_to_date = today + timedelta(days=1)
                    else:
                        req_from_date = comp_default_from
                        req_to_date = today + timedelta(days=1)

                    req_xml = TallyXmlBuilder.build_sales_vouchers_request(
                        company_name=comp,
                        from_date=req_from_date,
                        to_date=req_to_date,
                        alter_id=alter_id,
                        require_einvoice=require_einvoice,
                    )
                    try:
                        req_started_at = time.time()
                        resp_xml = await TallyHttpClient.post_xml(
                            ep_host, ep_port, req_xml, ep_url, timeout=45.0
                        )
                        req_elapsed = time.time() - req_started_at
                        if not record_empty_history:
                            cls._last_full_alter_poll_at[alter_key] = time.time()
                            if not force_full and req_elapsed > cls._SLOW_RESPONSE_THRESHOLD_SEC:
                                cls._endpoint_cooldown_until[base_url] = time.time() + cls._SLOW_RESPONSE_COOLDOWN_SEC
                                logger.info(
                                    f"[TallySync] Tally on {base_url} took {req_elapsed:.1f}s; backing off background polls for "
                                    f"{int(cls._SLOW_RESPONSE_COOLDOWN_SEC)}s to prevent Tally UI lag."
                                )
                    except Exception as e:
                        if isinstance(e, PermissionError):
                            cls._cached_probe_results = None
                        cooldown = cls._TIMEOUT_COOLDOWN_SEC if isinstance(e, httpx.TimeoutException) else cls._ENDPOINT_ERROR_COOLDOWN_SEC
                        cls._endpoint_cooldown_until[base_url] = time.time() + cooldown
                        if record_empty_history:
                            raise
                        logger.warning(f"[TallySync] Skipping {base_url} ({comp}) for {int(cooldown)}s after error: {e}")
                        break

                    parsed_vouchers = TallyXmlParser.parse_sales_vouchers(resp_xml, default_company=comp)
                    if (
                        not parsed_vouchers
                        and not force_full
                        and from_date is None
                        and to_date is None
                        and alter_id is not None
                        and alter_id > 0
                        and alter_key not in cls._verified_alter_keys
                    ):
                        cls._verified_alter_keys.add(alter_key)
                        actual_max = await cls._fetch_company_max_alter_id(ep_host, ep_port, ep_url, comp)
                        if actual_max is not None and actual_max < alter_id:
                            logger.warning(
                                f"[TallySync] Resetting stale AlterID for {alter_key} ({alter_id} -> {actual_max}) and resyncing last 10 days"
                            )
                            cls._endpoint_alter_ids[alter_key] = actual_max
                            alter_cache_dirty = True
                            alter_id = None
                            req_from_date = lookback_from_date
                            req_to_date = today
                            heal_req = TallyXmlBuilder.build_sales_vouchers_request(
                                company_name=comp,
                                from_date=lookback_from_date,
                                to_date=today,
                                alter_id=None,
                                require_einvoice=require_einvoice,
                            )
                            try:
                                resp_xml = await TallyHttpClient.post_xml(
                                    ep_host, ep_port, heal_req, ep_url, timeout=45.0
                                )
                                parsed_vouchers = TallyXmlParser.parse_sales_vouchers(resp_xml, default_company=comp)
                            except Exception as he:
                                logger.debug(f"[TallySync] Heal today sync skipped for {comp}: {he}")

                    if not active_company:
                        detected_comps = TallyXmlParser.parse_companies(resp_xml)
                        if detected_comps:
                            active_company = detected_comps[0].get("name")
                            cfg.company_name = active_company
                            if history:
                                history.company_name = active_company

                    ep_max_alter = max(
                        [v["alter_id"] for v in parsed_vouchers if v.get("alter_id") is not None],
                        default=cls._endpoint_alter_ids.get(alter_key, 0),
                    )
                    if alter_id is not None:
                        parsed_vouchers = [
                            v for v in parsed_vouchers
                            if v.get("alter_id") is None or v["alter_id"] > alter_id
                        ]
                    if not force_full and req_from_date is not None and req_to_date is not None:
                        parsed_vouchers = [
                            v for v in parsed_vouchers
                            if (v.get("is_cancelled") or v.get("is_deleted"))
                            or (
                                v.get("voucher_date") is not None
                                and req_from_date <= v["voucher_date"] <= req_to_date
                            )
                        ]
                    if require_einvoice:
                        parsed_vouchers = [
                            v for v in parsed_vouchers
                            if v.get("has_einvoice") or v.get("is_cancelled") or v.get("is_deleted")
                        ]

                    # Filter out already-fetched and already-dispatched non-cancelled bills
                    # before counting fetched_count or running process_vouchers
                    if parsed_vouchers:
                        disp_res = await db.execute(
                            select(func.lower(func.trim(OutwardBatch.bill_number))).where(
                                OutwardBatch.bill_number.is_not(None),
                                OutwardBatch.is_cancelled == False,
                            )
                        )
                        disp_nums = {b for (b,) in disp_res.all() if b}

                        inc_guids = {v.get("guid") for v in parsed_vouchers if v.get("guid")}
                        inc_vnums = {
                            (v.get("voucher_number") or "").strip().lower()
                            for v in parsed_vouchers
                            if v.get("voucher_number")
                        }
                        known_guids: set[str] = set()
                        known_vnum_dates: set[Tuple[str, Any]] = set()
                        if inc_guids or inc_vnums:
                            k_conds = []
                            if inc_guids:
                                k_conds.append(TallySalesVoucher.guid.in_(inc_guids))
                            if inc_vnums:
                                k_conds.append(func.lower(func.trim(TallySalesVoucher.voucher_number)).in_(inc_vnums))
                            k_res = await db.execute(
                                select(
                                    TallySalesVoucher.guid,
                                    TallySalesVoucher.voucher_number,
                                    TallySalesVoucher.voucher_date,
                                ).where(or_(*k_conds))
                            )
                            for g_val, vn_val, vd_val in k_res.all():
                                if g_val:
                                    known_guids.add(g_val)
                                if vn_val:
                                    known_vnum_dates.add((vn_val.strip().lower(), vd_val))

                        unseen_or_cancelled: List[Dict[str, Any]] = []
                        for pv in parsed_vouchers:
                            if pv.get("is_cancelled") or pv.get("is_deleted"):
                                unseen_or_cancelled.append(pv)
                                continue
                            pv_guid = pv.get("guid")
                            pv_vnum = (pv.get("voucher_number") or "").strip().lower()
                            pv_vdate = pv.get("voucher_date") or pv.get("date")
                            if isinstance(pv_vdate, str):
                                pv_vdate = parse_tally_date(pv_vdate)
                            if pv_guid and pv_guid in known_guids:
                                continue
                            if pv_vnum and pv_vnum in disp_nums:
                                continue
                            if pv_vnum and pv_vdate is not None and (pv_vnum, pv_vdate) in known_vnum_dates:
                                continue
                            unseen_or_cancelled.append(pv)
                        parsed_vouchers = unseen_or_cancelled

                    fetched_count += len(parsed_vouchers)
                    if parsed_vouchers:
                        c_new, c_upd, c_can = await cls.process_vouchers(
                            db, parsed_vouchers, company_name=comp
                        )
                        created += c_new
                        updated += c_upd
                        cancelled += c_can

                    if ep_max_alter:
                        prev_alter = cls._endpoint_alter_ids.get(alter_key, 0)
                        if ep_max_alter > prev_alter:
                            cls._endpoint_alter_ids[alter_key] = ep_max_alter
                            alter_cache_dirty = True
                        if ep_max_alter > cfg.last_alter_id:
                            cfg.last_alter_id = ep_max_alter
                    elif (
                        not force_full
                        and from_date is None
                        and to_date is None
                        and alter_key not in cls._endpoint_alter_ids
                    ):
                        # Seed baseline max AlterID for unseen/new-period Tally companies without importing historical bills
                        seed_max = await cls._fetch_company_max_alter_id(ep_host, ep_port, ep_url, comp)
                        if seed_max is not None:
                            cls._endpoint_alter_ids[alter_key] = seed_max
                            alter_cache_dirty = True

            if alter_cache_dirty:
                cls._save_alter_cache()

            cfg.last_sync_at = datetime.now()
            cfg.last_sync_status = "SUCCESS"
            cfg.last_sync_message = f"Synced {fetched_count} vouchers ({created} new, {updated} updated, {cancelled} cancelled)."

            if record_empty_history or created > 0 or updated > 0 or cancelled > 0:
                if not history:
                    history = TallySyncHistory(
                        sync_source=source,
                        company_name=active_company,
                        status="SUCCESS",
                        started_at=datetime.fromtimestamp(start_time),
                        from_date=from_date.isoformat() if from_date else None,
                        to_date=eff_to_date.isoformat() if eff_to_date else None,
                        last_alter_id=cfg.last_alter_id,
                    )
                    db.add(history)
                history.status = "SUCCESS"
                history.completed_at = datetime.now()
                history.vouchers_fetched = fetched_count
                history.vouchers_created = created
                history.vouchers_updated = updated
                history.vouchers_cancelled = cancelled
                history.last_alter_id = cfg.last_alter_id

            await db.commit()
            if history:
                await db.refresh(history)

            if created > 0 or updated > 0 or cancelled > 0 or record_empty_history:
                logger.info(
                    f"[TallySync] Complete in {time.time()-start_time:.2f}s across {len(reachable)} host(s): "
                    f"{fetched_count} fetched, {created} created, {updated} updated, {cancelled} cancelled."
                )
            return history

        except Exception as ex:
            err_msg = str(ex)
            if record_empty_history or "ConnectError" not in err_msg:
                logger.error(f"[TallySync] Failed: {err_msg}")
            else:
                logger.debug(f"[TallySync] Tick connect status: {err_msg}")

            cfg.last_sync_status = "FAILED"
            cfg.last_sync_message = err_msg

            if record_empty_history:
                if not history:
                    history = TallySyncHistory(
                        sync_source=source,
                        company_name=active_company,
                        status="FAILED",
                        started_at=datetime.fromtimestamp(start_time),
                    )
                    db.add(history)
                history.status = "FAILED"
                history.completed_at = datetime.now()
                history.error_message = err_msg
                await db.commit()
                await db.refresh(history)
                return history
            else:
                await db.commit()
                return None


# ---------------------------------------------------------------------------
# Background Periodic Sync Worker
# ---------------------------------------------------------------------------

class TallyBackgroundWorker:
    _instance: Optional["TallyBackgroundWorker"] = None
    _lock: asyncio.Lock = asyncio.Lock()
    _is_running: bool = False
    _task: Optional[asyncio.Task] = None

    def __init__(self):
        self._is_syncing = False

    @classmethod
    def get_instance(cls) -> "TallyBackgroundWorker":
        if cls._instance is None:
            cls._instance = TallyBackgroundWorker()
        return cls._instance

    @property
    def is_syncing(self) -> bool:
        return self._is_syncing

    def start(self):
        if self._is_running:
            return
        self._is_running = True
        self._task = asyncio.create_task(self._worker_loop())
        logger.info("[TallyWorker] Background sync worker started.")

    def stop(self):
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("[TallyWorker] Background sync worker stopped.")

    async def _worker_loop(self):
        # Wait 10 seconds after server startup so FastAPI/DB initialization settles before first Tally poll
        await asyncio.sleep(10)
        logger.info("[TallyWorker] Polling Tally hosts gently (date-scoped bills + 5m new-model check)...")
        bill_poll_sec = max(getattr(settings, "tally_sync_interval_seconds", 25) or 25, 15)
        last_stock_item_poll_at = 0.0
        while self._is_running:
            sleep_time = bill_poll_sec
            try:
                async with AsyncSessionLocal() as session:
                    cfg = await TallySyncService.get_or_create_config(session)
                    tally_settings = TallySyncService.get_tally_settings()

                    master_enabled = tally_settings.get("auto_sync", True) and cfg.is_enabled and cfg.auto_sync
                    any_instance_enabled = tally_settings.get("enable_tally_1", True) or tally_settings.get("enable_tally_2", True)

                    if master_enabled and any_instance_enabled:
                        endpoints = TallySyncService.get_configured_endpoints(cfg)
                        all_unauthorized = bool(endpoints) and all(
                            TallyHttpClient.is_unauthorized_url(TallyHttpClient.get_url(h, p, u)) is not None
                            for h, p, u in endpoints
                        )
                        if all_unauthorized:
                            # Strictly stop background fetching while Tally reports Unauthorized Access
                            sleep_time = 30
                        else:
                            async with self._lock:
                                self._is_syncing = True
                                try:
                                    # 1. Fetch newly generated sales bills (last 7 days + AlterID filter)
                                    await TallySyncService.perform_sync(
                                        session,
                                        source="DIRECT_HTTP",
                                        record_empty_history=False,
                                    )
                                    # 2. Check newly created Tally StockItems only every 5 minutes (not every poll!)
                                    now_ts = time.time()
                                    if (now_ts - last_stock_item_poll_at) >= TallySyncService._STOCK_ITEM_POLL_INTERVAL_SEC:
                                        last_stock_item_poll_at = now_ts
                                        await asyncio.sleep(0.5)
                                        await TallySyncService.sync_new_stock_items_incremental(session)
                                except Exception as e:
                                    logger.debug(f"[TallyWorker] Background sync tick: {e}")
                                finally:
                                    self._is_syncing = False
                            sleep_time = bill_poll_sec
                    else:
                        # Auto-sync stopped or all instances disabled: idle sleep without polling Tally
                        sleep_time = 20
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[TallyWorker] Error in background sync loop: {e}")
                sleep_time = 8

            try:
                await asyncio.sleep(max(1, sleep_time))
            except asyncio.CancelledError:
                break

    async def run_manual_masters_sync(
        self,
        company_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Manually pulls Stock Groups (Categories), Stock Items (Products), and Shops (Ledgers)."""
        if self._lock.locked():
            raise RuntimeError("A Tally synchronization job is already running. Please wait for it to complete.")

        async with self._lock:
            self._is_syncing = True
            try:
                TallyHttpClient.clear_unauthorized()
                TallySyncService._cached_probe_results = None
                TallySyncService._startup_today_reconciled_keys.clear()
                async with AsyncSessionLocal() as session:
                    return await TallySyncService.sync_masters_from_tally(
                        session,
                        company_name=company_name,
                    )
            finally:
                self._is_syncing = False

    async def run_manual_sync(
        self,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        company_name: Optional[str] = None,
        force_full: bool = False,
    ) -> TallySyncHistory:
        """Triggers an immediate sync safely without overlapping."""
        if self._lock.locked():
            raise RuntimeError("A Tally synchronization job is already running. Please wait for it to complete.")

        async with self._lock:
            self._is_syncing = True
            try:
                TallyHttpClient.clear_unauthorized()
                TallySyncService._cached_probe_results = None
                TallySyncService._startup_today_reconciled_keys.clear()
                async with AsyncSessionLocal() as session:
                    history = await TallySyncService.perform_sync(
                        session,
                        from_date=from_date,
                        to_date=to_date,
                        company_name=company_name,
                        force_full=force_full,
                        source="MANUAL",
                    )
                    return history
            finally:
                self._is_syncing = False
