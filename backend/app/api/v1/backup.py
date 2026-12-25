import json
import logging
import uuid
from datetime import date, datetime, timezone
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple, Type

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import Boolean, Date, DateTime, Enum as SAEnum, Float, Integer, delete, func, select
from sqlalchemy.dialects.postgresql import JSONB, UUID, insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.core.timezone import now_ist
from app.core.websocket_manager import ws_manager
from app.database import get_db
from app.models.audit import AuditLog
from app.models.base import Base
from app.models.category import Category
from app.models.device import Device
from app.models.history import SerialHistory
from app.models.inward import InwardBatch, InwardLine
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
from app.models.user import User

logger = logging.getLogger("ga.backup")

router = APIRouter(prefix="/backup", tags=["backup"])

# Ordered strictly parent-before-child for safe FK insertion.
# Deletion for full replace runs in reverse order.
BACKUP_TABLES: List[Tuple[str, Type[Base]]] = [
    ("users", User),
    ("devices", Device),
    ("categories", Category),
    ("shops", Shop),
    ("products", Product),
    ("serial_numbers", SerialNumber),
    ("inward_batches", InwardBatch),
    ("inward_lines", InwardLine),
    ("outward_batches", OutwardBatch),
    ("outward_lines", OutwardLine),
    ("returns", Return),
    ("serial_history", SerialHistory),
    ("audit_log", AuditLog),
    ("tally_configs", TallyConfig),
    ("tally_sales_vouchers", TallySalesVoucher),
    ("tally_voucher_items", TallyVoucherItem),
    ("tally_sync_histories", TallySyncHistory),
]

TABLE_NAME_SET = {name for name, _ in BACKUP_TABLES}


class RestoreRequest(BaseModel):
    backup: Dict[str, Any]
    mode: Literal["replace", "merge"] = "replace"


def _serialize_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, uuid.UUID):
        return str(val)
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if hasattr(val, "value"):  # Enum
        return val.value
    return val


def _serialize_row(model_cls: Type[Base], row_obj: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for col in model_cls.__table__.columns:
        out[col.name] = _serialize_value(getattr(row_obj, col.name))
    return out


def _coerce_value(col: Any, val: Any) -> Any:
    if val is None:
        return None

    col_type = col.type

    if isinstance(col_type, UUID) or getattr(col_type, "as_uuid", False):
        return val if isinstance(val, uuid.UUID) else uuid.UUID(str(val))

    if isinstance(col_type, SAEnum):
        enum_cls = getattr(col_type, "enum_class", None)
        if enum_cls is not None:
            if isinstance(val, enum_cls):
                return val
            return enum_cls(str(val))
        return str(val)

    if isinstance(col_type, DateTime):
        if isinstance(val, datetime):
            return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

    if isinstance(col_type, Date):
        if isinstance(val, date) and not isinstance(val, datetime):
            return val
        return date.fromisoformat(str(val)[:10])

    if isinstance(col_type, Boolean):
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        return str(val).strip().lower() in ("true", "1", "yes", "t", "y")

    if isinstance(col_type, Integer):
        return int(val)

    if isinstance(col_type, Float):
        return float(val)

    if isinstance(col_type, JSONB):
        if isinstance(val, str):
            return json.loads(val)
        return val

    return str(val)


def _get_column_default(col: Any, admin_id: Optional[uuid.UUID] = None) -> Any:
    """Safe fallback for non-nullable columns when missing or null in raw backup data."""
    if col.default is not None and col.default.is_scalar:
        return col.default.arg

    if col.name == "id":
        return uuid.uuid4()
    if col.name in ("created_at", "updated_at"):
        return now_ist()
    if col.name in ("dispatched_by_user_id", "received_by_user_id", "user_id"):
        return admin_id or uuid.UUID("656f2005-9e50-4d61-9009-e9356e0a9c46")

    if col.server_default is not None:
        sd_arg = str(getattr(col.server_default, "arg", "")).strip().lower()
        if "false" in sd_arg:
            return False
        if "true" in sd_arg:
            return True
        if "now()" in sd_arg or "current_timestamp" in sd_arg:
            return now_ist()
        if sd_arg.isdigit():
            return int(sd_arg)
        if sd_arg in ("''", "''''"):
            return ""

    col_type = col.type
    if isinstance(col_type, Boolean):
        return True if col.name in ("is_active", "is_enabled", "auto_sync") else False
    if isinstance(col_type, Integer):
        return 1 if col.name in ("quantity", "sync_interval_minutes") else 0
    if isinstance(col_type, Float):
        return 0.0
    if isinstance(col_type, Date):
        return date.today()
    if isinstance(col_type, DateTime):
        return now_ist()
    if isinstance(col_type, (UUID,)) or getattr(col_type, "as_uuid", False):
        return uuid.uuid4()
    if isinstance(col_type, SAEnum):
        enum_cls = getattr(col_type, "enum_class", None)
        if enum_cls:
            for ev in enum_cls:
                return ev
        return "available" if col.name == "status" else "inward"
    if isinstance(col_type, JSONB):
        return {}

    if col.name == "voucher_type":
        return "Sales"
    if col.name == "source":
        return "MANUAL"
    if col.name == "reason":
        return "Restored Record"
    if col.name == "action":
        return "RESTORE"
    if col.name == "entity_type":
        return "system"

    return ""


def _coerce_row(
    model_cls: Type[Base],
    raw_row: Dict[str, Any],
    table_name: str,
    idx: int,
    admin_id: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    if not isinstance(raw_row, dict):
        raise ValueError(f"Row {idx} in '{table_name}' must be an object.")

    coerced: Dict[str, Any] = {}
    for col in model_cls.__table__.columns:
        raw_val = raw_row.get(col.name)
        if raw_val is not None:
            try:
                coerced[col.name] = _coerce_value(col, raw_val)
            except Exception:
                if not col.nullable:
                    coerced[col.name] = _get_column_default(col, admin_id)
                else:
                    coerced[col.name] = None
        else:
            if col.nullable:
                coerced[col.name] = None
            else:
                coerced[col.name] = _get_column_default(col, admin_id)
    return coerced


def _validate_and_prepare_backup(
    backup_payload: Dict[str, Any],
    mode: Literal["replace", "merge"],
    admin_id: Optional[uuid.UUID] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    if not isinstance(backup_payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Backup payload must be a JSON object.",
        )

    data_section = backup_payload.get("data")
    if not isinstance(data_section, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid backup format: missing 'data' object.",
        )

    matched_tables = [k for k in data_section.keys() if k in TABLE_NAME_SET]
    if not matched_tables:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid backup file: no recognized GA STOCK database tables found in 'data'.",
        )

    prepared: Dict[str, List[Dict[str, Any]]] = {}
    for table_name, model_cls in BACKUP_TABLES:
        raw_rows = data_section.get(table_name, [])
        if raw_rows is None:
            raw_rows = []
        if not isinstance(raw_rows, list):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid backup format: 'data.{table_name}' must be an array.",
            )

        coerced_rows: List[Dict[str, Any]] = []
        for idx, raw_row in enumerate(raw_rows):
            try:
                coerced_rows.append(_coerce_row(model_cls, raw_row, table_name, idx, admin_id))
            except ValueError as err:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(err),
                ) from err
        prepared[table_name] = coerced_rows

    if mode == "replace":
        users_rows = prepared.get("users", [])
        has_active_admin = any(
            str(getattr(u.get("role"), "value", u.get("role"))).lower() == "admin"
            and bool(u.get("is_active", False))
            for u in users_rows
        )
        if not has_active_admin:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Full Replace restore blocked: backup must contain at least one active admin user "
                    "in 'data.users' so you are not locked out."
                ),
            )

    return prepared


def _reconcile_foreign_keys(
    prepared: Dict[str, List[Dict[str, Any]]],
    admin: User,
    existing_ids: Optional[Dict[str, set]] = None,
    existing_general_cat_id: Optional[uuid.UUID] = None,
) -> None:
    """
    Ensure every child row references valid parent records.
    Inject fallback records or reassign orphaned FKs so foreign key constraints are never violated.
    """
    admin_id = admin.id
    existing = existing_ids or {}

    # 1. Categories & Products
    known_cat_ids = {c["id"] for c in prepared.get("categories", []) if c.get("id")} | existing.get("categories", set())
    known_cat_by_lower = {
        (c.get("name") or "").strip().lower(): c["id"]
        for c in prepared.get("categories", [])
        if c.get("id") and c.get("name")
    }
    fallback_cat_id = (
        existing_general_cat_id
        or known_cat_by_lower.get("general")
        or uuid.UUID("00000000-0000-0000-0000-000000000001")
    )
    cat_injected = False
    for prod in prepared.get("products", []):
        if prod.get("category_id") not in known_cat_ids:
            if not cat_injected and fallback_cat_id not in known_cat_ids:
                prepared.setdefault("categories", []).insert(
                    0,
                    {
                        "id": fallback_cat_id,
                        "name": "General",
                        "has_dual_serial": False,
                        "is_active": True,
                        "source": "SYSTEM",
                        "created_at": now_ist(),
                        "updated_at": now_ist(),
                    },
                )
                known_cat_ids.add(fallback_cat_id)
                cat_injected = True
            prod["category_id"] = fallback_cat_id

    # 2. Users FKs
    known_user_ids = {u["id"] for u in prepared.get("users", []) if u.get("id")} | existing.get("users", set())
    known_user_ids.add(admin_id)

    for ib in prepared.get("inward_batches", []):
        if ib.get("received_by_user_id") not in known_user_ids:
            ib["received_by_user_id"] = admin_id
        if ib.get("verified_by_user_id") and ib.get("verified_by_user_id") not in known_user_ids:
            ib["verified_by_user_id"] = None

    for ob in prepared.get("outward_batches", []):
        if ob.get("dispatched_by_user_id") not in known_user_ids:
            ob["dispatched_by_user_id"] = admin_id
        if ob.get("cancelled_by_user_id") and ob.get("cancelled_by_user_id") not in known_user_ids:
            ob["cancelled_by_user_id"] = None

    for ret in prepared.get("returns", []):
        if ret.get("received_by_user_id") not in known_user_ids:
            ret["received_by_user_id"] = admin_id
        if ret.get("approved_by_user_id") and ret.get("approved_by_user_id") not in known_user_ids:
            ret["approved_by_user_id"] = None

    for hist in prepared.get("serial_history", []):
        if hist.get("user_id") not in known_user_ids:
            hist["user_id"] = admin_id

    for al in prepared.get("audit_log", []):
        if al.get("user_id") and al.get("user_id") not in known_user_ids:
            al["user_id"] = admin_id

    for dev in prepared.get("devices", []):
        if dev.get("approved_by_user_id") and dev.get("approved_by_user_id") not in known_user_ids:
            dev["approved_by_user_id"] = None

    for tv in prepared.get("tally_sales_vouchers", []):
        if tv.get("processed_by_user_id") and tv.get("processed_by_user_id") not in known_user_ids:
            tv["processed_by_user_id"] = None

    # 3. Devices FK in batches, returns, audit, and history (device_id is nullable)
    known_device_ids = {d["id"] for d in prepared.get("devices", []) if d.get("id")} | existing.get("devices", set())
    for ib in prepared.get("inward_batches", []):
        if ib.get("device_id") and ib.get("device_id") not in known_device_ids:
            ib["device_id"] = None
    for ob in prepared.get("outward_batches", []):
        if ob.get("device_id") and ob.get("device_id") not in known_device_ids:
            ob["device_id"] = None
    for ret in prepared.get("returns", []):
        if ret.get("device_id") and ret.get("device_id") not in known_device_ids:
            ret["device_id"] = None
    for hist in prepared.get("serial_history", []):
        if hist.get("device_id") and hist.get("device_id") not in known_device_ids:
            hist["device_id"] = None
    for al in prepared.get("audit_log", []):
        if al.get("device_id") and al.get("device_id") not in known_device_ids:
            al["device_id"] = None

    # 4. Shops
    known_shop_ids = {s["id"] for s in prepared.get("shops", []) if s.get("id")} | existing.get("shops", set())
    fallback_shop_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
    shop_injected = False

    def _ensure_shop(sid: Any) -> uuid.UUID:
        nonlocal shop_injected
        if sid in known_shop_ids:
            return sid
        if not shop_injected and fallback_shop_id not in known_shop_ids:
            prepared.setdefault("shops", []).insert(
                0,
                {
                    "id": fallback_shop_id,
                    "name": "Main Godown / Direct",
                    "city": "Local",
                    "source": "SYSTEM",
                    "is_active": True,
                    "created_at": now_ist(),
                    "updated_at": now_ist(),
                },
            )
            known_shop_ids.add(fallback_shop_id)
            shop_injected = True
        return fallback_shop_id

    for ob in prepared.get("outward_batches", []):
        ob["shop_id"] = _ensure_shop(ob.get("shop_id"))
    for ol in prepared.get("outward_lines", []):
        ol["shop_id"] = _ensure_shop(ol.get("shop_id"))
    for ret in prepared.get("returns", []):
        ret["shop_id"] = _ensure_shop(ret.get("shop_id"))
    for sn in prepared.get("serial_numbers", []):
        if sn.get("current_shop_id") and sn.get("current_shop_id") not in known_shop_ids:
            sn["current_shop_id"] = None
    for hist in prepared.get("serial_history", []):
        if hist.get("shop_id") and hist.get("shop_id") not in known_shop_ids:
            hist["shop_id"] = None

    # 5. Products FK in serials, batches, lines, returns, voucher items
    known_product_ids = {p["id"] for p in prepared.get("products", []) if p.get("id")} | existing.get("products", set())
    fallback_prod_id = uuid.UUID("00000000-0000-0000-0000-000000000003")
    prod_injected = False

    def _ensure_product(pid: Any) -> uuid.UUID:
        nonlocal prod_injected
        if pid in known_product_ids:
            return pid
        if not prod_injected and fallback_prod_id not in known_product_ids:
            cat_target = fallback_cat_id if fallback_cat_id in known_cat_ids else next(iter(known_cat_ids), None)
            if cat_target is None:
                prepared.setdefault("categories", []).insert(
                    0,
                    {
                        "id": fallback_cat_id,
                        "name": "General",
                        "has_dual_serial": False,
                        "is_active": True,
                        "source": "SYSTEM",
                        "created_at": now_ist(),
                        "updated_at": now_ist(),
                    },
                )
                known_cat_ids.add(fallback_cat_id)
                cat_target = fallback_cat_id
            prepared.setdefault("products", []).insert(
                0,
                {
                    "id": fallback_prod_id,
                    "name": "General Restored Model",
                    "sku": None,
                    "category_id": cat_target,
                    "brand": "GENERAL",
                    "model": "RESTORED-MODEL",
                    "unit": "piece",
                    "serial_number_required": True,
                    "opening_stock_qty": 0,
                    "current_stock_qty": 0,
                    "has_had_inward": False,
                    "is_active": True,
                    "tally_stock_qty": 0,
                    "source": "SYSTEM",
                    "created_at": now_ist(),
                    "updated_at": now_ist(),
                },
            )
            known_product_ids.add(fallback_prod_id)
            prod_injected = True
        return fallback_prod_id

    for sn in prepared.get("serial_numbers", []):
        sn["product_id"] = _ensure_product(sn.get("product_id"))
    for ib in prepared.get("inward_batches", []):
        ib["product_id"] = _ensure_product(ib.get("product_id"))
    for ob in prepared.get("outward_batches", []):
        ob["product_id"] = _ensure_product(ob.get("product_id"))
    for ol in prepared.get("outward_lines", []):
        ol["product_id"] = _ensure_product(ol.get("product_id"))
    for ret in prepared.get("returns", []):
        ret["product_id"] = _ensure_product(ret.get("product_id"))
    for vi in prepared.get("tally_voucher_items", []):
        if vi.get("product_id") and vi.get("product_id") not in known_product_ids:
            vi["product_id"] = None

    # 6. Serial Number ID & Batch IDs
    known_serial_ids = {s["id"] for s in prepared.get("serial_numbers", []) if s.get("id")} | existing.get("serial_numbers", set())
    known_inward_batch_ids = {b["id"] for b in prepared.get("inward_batches", []) if b.get("id")} | existing.get("inward_batches", set())
    known_outward_batch_ids = {b["id"] for b in prepared.get("outward_batches", []) if b.get("id")} | existing.get("outward_batches", set())
    known_outward_line_ids = {ol["id"] for ol in prepared.get("outward_lines", []) if ol.get("id")} | existing.get("outward_lines", set())
    known_return_ids = {r["id"] for r in prepared.get("returns", []) if r.get("id")} | existing.get("returns", set())

    for ol in prepared.get("outward_lines", []):
        if ol.get("serial_number_id") and ol.get("serial_number_id") not in known_serial_ids:
            ol["serial_number_id"] = None
    for ret in prepared.get("returns", []):
        if ret.get("serial_number_id") and ret.get("serial_number_id") not in known_serial_ids:
            ret["serial_number_id"] = None
        if ret.get("outward_line_id") and ret.get("outward_line_id") not in known_outward_line_ids:
            ret["outward_line_id"] = None
    for hist in prepared.get("serial_history", []):
        if hist.get("serial_number_id") and hist.get("serial_number_id") not in known_serial_ids:
            hist["serial_number_id"] = None
        if hist.get("inward_batch_id") and hist.get("inward_batch_id") not in known_inward_batch_ids:
            hist["inward_batch_id"] = None
        if hist.get("outward_batch_id") and hist.get("outward_batch_id") not in known_outward_batch_ids:
            hist["outward_batch_id"] = None
        if hist.get("return_id") and hist.get("return_id") not in known_return_ids:
            hist["return_id"] = None

    prepared["inward_lines"] = [
        il
        for il in prepared.get("inward_lines", [])
        if il.get("batch_id") in known_inward_batch_ids and il.get("serial_number_id") in known_serial_ids
    ]

    prepared["outward_lines"] = [
        ol
        for ol in prepared.get("outward_lines", [])
        if ol.get("batch_id") in known_outward_batch_ids
    ]

    # 7. Tally vouchers and items
    known_voucher_ids = {v["id"] for v in prepared.get("tally_sales_vouchers", []) if v.get("id")} | existing.get("tally_sales_vouchers", set())
    prepared["tally_voucher_items"] = [
        vi
        for vi in prepared.get("tally_voucher_items", [])
        if vi.get("voucher_id") in known_voucher_ids
    ]


async def _prepare_merge_id_mappings(
    db: AsyncSession,
    prepared: Dict[str, List[Dict[str, Any]]],
) -> Tuple[Dict[str, set], Optional[uuid.UUID]]:
    """
    In 'merge' mode, match backup rows against existing DB rows sharing natural unique keys
    (username, device_uid, category name, product SKU/name, serial_number, voucher guid)
    and remap child FKs to the surviving DB UUIDs so skipping existing parents never breaks children.
    """
    existing_ids: Dict[str, set] = {}

    # Existing ID sets for tables whose children might reference already-present rows
    for t_name, m_cls in (
        ("shops", Shop),
        ("inward_batches", InwardBatch),
        ("outward_batches", OutwardBatch),
        ("outward_lines", OutwardLine),
        ("returns", Return),
    ):
        res = await db.execute(select(m_cls.id))
        existing_ids[t_name] = set(res.scalars().all())

    # 1. Users (unique username)
    user_rows = (await db.execute(select(User.id, User.username))).all()
    existing_ids["users"] = {uid for uid, _ in user_rows}
    user_by_name = {uname.strip().lower(): uid for uid, uname in user_rows if uname}
    user_remap: Dict[uuid.UUID, uuid.UUID] = {}
    filtered_users = []
    for u in prepared.get("users", []):
        uname = (u.get("username") or "").strip().lower()
        target_id = user_by_name.get(uname)
        if target_id and target_id != u.get("id"):
            if u.get("id"):
                user_remap[u["id"]] = target_id
            continue
        if uname:
            user_by_name.setdefault(uname, u["id"])
        filtered_users.append(u)
    prepared["users"] = filtered_users
    if user_remap:
        for t_name, col in (
            ("inward_batches", "received_by_user_id"),
            ("outward_batches", "dispatched_by_user_id"),
            ("outward_batches", "cancelled_by_user_id"),
            ("returns", "received_by_user_id"),
            ("returns", "approved_by_user_id"),
            ("serial_history", "user_id"),
            ("audit_log", "user_id"),
            ("devices", "approved_by_user_id"),
            ("tally_sales_vouchers", "processed_by_user_id"),
        ):
            for row in prepared.get(t_name, []):
                if row.get(col) in user_remap:
                    row[col] = user_remap[row[col]]

    # 2. Devices (unique device_uid)
    dev_rows = (await db.execute(select(Device.id, Device.device_uid))).all()
    existing_ids["devices"] = {did for did, _ in dev_rows}
    dev_by_uid = {uid_str.strip(): did for did, uid_str in dev_rows if uid_str}
    dev_remap: Dict[uuid.UUID, uuid.UUID] = {}
    filtered_devices = []
    for d in prepared.get("devices", []):
        duid = (d.get("device_uid") or "").strip()
        target_id = dev_by_uid.get(duid)
        if target_id and target_id != d.get("id"):
            if d.get("id"):
                dev_remap[d["id"]] = target_id
            continue
        if duid:
            dev_by_uid.setdefault(duid, d["id"])
        filtered_devices.append(d)
    prepared["devices"] = filtered_devices
    if dev_remap:
        for t_name in ("inward_batches", "outward_batches", "returns", "serial_history", "audit_log"):
            for row in prepared.get(t_name, []):
                if row.get("device_id") in dev_remap:
                    row["device_id"] = dev_remap[row["device_id"]]

    # 3. Categories (unique name)
    cat_rows = (await db.execute(select(Category.id, Category.name))).all()
    existing_ids["categories"] = {cid for cid, _ in cat_rows}
    cat_by_name = {cname.strip().lower(): cid for cid, cname in cat_rows if cname}
    cat_remap: Dict[uuid.UUID, uuid.UUID] = {}
    filtered_cats = []
    for c in prepared.get("categories", []):
        cname = (c.get("name") or "").strip().lower()
        target_id = cat_by_name.get(cname)
        if target_id and target_id != c.get("id"):
            if c.get("id"):
                cat_remap[c["id"]] = target_id
            continue
        if cname:
            cat_by_name.setdefault(cname, c["id"])
        filtered_cats.append(c)
    prepared["categories"] = filtered_cats
    if cat_remap:
        for prod in prepared.get("products", []):
            if prod.get("category_id") in cat_remap:
                prod["category_id"] = cat_remap[prod["category_id"]]

    # 4. Products (unique sku, plus remap matching SKU)
    prod_rows = (await db.execute(select(Product.id, Product.sku))).all()
    existing_ids["products"] = {pid for pid, _ in prod_rows}
    prod_by_sku = {psku.strip(): pid for pid, psku in prod_rows if psku}
    prod_remap: Dict[uuid.UUID, uuid.UUID] = {}
    filtered_prods = []
    for p in prepared.get("products", []):
        psku = (p.get("sku") or "").strip() if p.get("sku") else None
        target_id = prod_by_sku.get(psku) if psku else None
        if target_id and target_id != p.get("id"):
            if p.get("id"):
                prod_remap[p["id"]] = target_id
            continue
        if psku:
            prod_by_sku.setdefault(psku, p["id"])
        filtered_prods.append(p)
    prepared["products"] = filtered_prods
    if prod_remap:
        for t_name in ("serial_numbers", "inward_batches", "outward_batches", "outward_lines", "returns", "tally_voucher_items"):
            for row in prepared.get(t_name, []):
                if row.get("product_id") in prod_remap:
                    row["product_id"] = prod_remap[row["product_id"]]

    # 5. Serial Numbers (unique serial_number)
    sn_rows = (await db.execute(select(SerialNumber.id, SerialNumber.serial_number))).all()
    existing_ids["serial_numbers"] = {sid for sid, _ in sn_rows}
    sn_by_num = {snum.strip(): sid for sid, snum in sn_rows if snum}
    sn_remap: Dict[uuid.UUID, uuid.UUID] = {}
    filtered_sns = []
    for sn in prepared.get("serial_numbers", []):
        snum = (sn.get("serial_number") or "").strip()
        target_id = sn_by_num.get(snum)
        if target_id and target_id != sn.get("id"):
            if sn.get("id"):
                sn_remap[sn["id"]] = target_id
            continue
        if snum:
            sn_by_num.setdefault(snum, sn["id"])
        filtered_sns.append(sn)
    prepared["serial_numbers"] = filtered_sns
    if sn_remap:
        for t_name in ("inward_lines", "outward_lines", "returns", "serial_history"):
            for row in prepared.get(t_name, []):
                if row.get("serial_number_id") in sn_remap:
                    row["serial_number_id"] = sn_remap[row["serial_number_id"]]

    # 6. Tally Vouchers (unique guid)
    tv_rows = (await db.execute(select(TallySalesVoucher.id, TallySalesVoucher.guid))).all()
    existing_ids["tally_sales_vouchers"] = {tid for tid, _ in tv_rows}
    tv_by_guid = {tguid.strip(): tid for tid, tguid in tv_rows if tguid}
    tv_remap: Dict[uuid.UUID, uuid.UUID] = {}
    filtered_tvs = []
    for tv in prepared.get("tally_sales_vouchers", []):
        tguid = (tv.get("guid") or "").strip()
        target_id = tv_by_guid.get(tguid)
        if target_id and target_id != tv.get("id"):
            if tv.get("id"):
                tv_remap[tv["id"]] = target_id
            continue
        if tguid:
            tv_by_guid.setdefault(tguid, tv["id"])
        filtered_tvs.append(tv)
    prepared["tally_sales_vouchers"] = filtered_tvs
    if tv_remap:
        for vi in prepared.get("tally_voucher_items", []):
            if vi.get("voucher_id") in tv_remap:
                vi["voucher_id"] = tv_remap[vi["voucher_id"]]

    return existing_ids, cat_by_name.get("general")


async def _execute_restore(
    db: AsyncSession,
    admin: User,
    prepared: Dict[str, List[Dict[str, Any]]],
    mode: Literal["replace", "merge"],
    source_exported_at: Optional[str] = None,
) -> Dict[str, Any]:
    existing_ids: Dict[str, set] = {}
    existing_general_cat_id: Optional[uuid.UUID] = None
    if mode == "merge":
        existing_ids, existing_general_cat_id = await _prepare_merge_id_mappings(db, prepared)

    _reconcile_foreign_keys(
        prepared,
        admin,
        existing_ids=existing_ids,
        existing_general_cat_id=existing_general_cat_id,
    )

    restored_counts: Dict[str, int] = {}

    if mode == "replace":
        # Delete children before parents to satisfy all foreign key constraints
        for table_name, model_cls in reversed(BACKUP_TABLES):
            await db.execute(delete(model_cls))

    # Insert parents before children in safe batch sizes below asyncpg's 32,767 bind-param limit
    for table_name, model_cls in BACKUP_TABLES:
        rows = prepared.get(table_name, [])
        if not rows:
            restored_counts[table_name] = 0
            continue

        num_cols = max(1, len(model_cls.__table__.columns))
        chunk_size = max(50, min(500, 20000 // num_cols))

        inserted_for_table = 0
        for start in range(0, len(rows), chunk_size):
            chunk = rows[start : start + chunk_size]
            stmt = pg_insert(model_cls.__table__).values(chunk)
            if mode == "merge":
                stmt = stmt.on_conflict_do_nothing()
                try:
                    # Savepoint isolates chunk failures so PostgreSQL never aborts the outer transaction
                    async with db.begin_nested():
                        res = await db.execute(stmt)
                        if res.rowcount is not None and res.rowcount >= 0:
                            inserted_for_table += res.rowcount
                except SQLAlchemyError as chunk_exc:
                    logger.warning(
                        f"Chunk insert for '{table_name}' hit constraint: {getattr(chunk_exc, 'orig', chunk_exc)}; falling back to row-by-row insertion."
                    )
                    for single_row in chunk:
                        try:
                            async with db.begin_nested():
                                single_stmt = (
                                    pg_insert(model_cls.__table__)
                                    .values([single_row])
                                    .on_conflict_do_nothing()
                                )
                                single_res = await db.execute(single_stmt)
                                if single_res.rowcount and single_res.rowcount > 0:
                                    inserted_for_table += single_res.rowcount
                        except Exception as row_exc:
                            logger.debug(f"Skipped row in '{table_name}': {row_exc}")
            else:
                try:
                    res = await db.execute(stmt)
                    inserted_for_table += len(chunk)
                except IntegrityError as chunk_exc:
                    orig_msg = str(getattr(chunk_exc, "orig", chunk_exc))
                    logger.error(
                        f"Full replace failed on table '{table_name}': {orig_msg}", exc_info=True
                    )
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Database constraint violation on '{table_name}': {orig_msg}. "
                            "Please verify backup data integrity."
                        ),
                    ) from chunk_exc

        restored_counts[table_name] = inserted_for_table

    # Ensure tally_configs table always has at least one active row
    tc_res = await db.execute(select(func.count()).select_from(TallyConfig))
    if int(tc_res.scalar() or 0) == 0:
        db.add(
            TallyConfig(
                host="192.168.1.12",
                port=9000,
                company_name="GLOBAL AGENCIES - 2025-26",
                is_enabled=True,
                auto_sync=True,
                sync_interval_minutes=2,
                last_alter_id=0,
                agent_token="ga-tally-secret-2026",
            )
        )
        restored_counts["tally_configs"] = restored_counts.get("tally_configs", 0) + 1

    # Check if current admin user still exists after restore so AuditLog FK is valid
    restored_user_ids = {u.get("id") for u in prepared.get("users", [])}
    audit_user_id: Optional[uuid.UUID] = None
    if mode == "merge" or admin.id in restored_user_ids:
        audit_user_id = admin.id

    db.add(
        AuditLog(
            user_id=audit_user_id,
            action="BACKUP_RESTORED",
            entity_type="system_backup",
            entity_id=mode,
            details={
                "mode": mode,
                "source_exported_at": source_exported_at,
                "restored_by": admin.username,
                "counts": restored_counts,
            },
        )
    )

    await db.commit()

    await ws_manager.broadcast(
        "backup_restored",
        {
            "mode": mode,
            "restored_at": now_ist().isoformat(),
            "total_records": sum(restored_counts.values()),
        },
    )

    return {
        "status": "success",
        "mode": mode,
        "restored_at": now_ist().isoformat(),
        "total_records": sum(restored_counts.values()),
        "counts": restored_counts,
    }


@router.get("/summary")
async def get_backup_summary(
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Dict[str, Any]:
    """Admin only: return live row counts for every table in the database."""
    counts: Dict[str, int] = {}
    for table_name, model_cls in BACKUP_TABLES:
        res = await db.execute(select(func.count()).select_from(model_cls))
        counts[table_name] = int(res.scalar() or 0)

    return {
        "generated_at": now_ist().isoformat(),
        "total_records": sum(counts.values()),
        "counts": counts,
    }


@router.get("/export")
async def export_full_backup(
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    download: bool = False,
):
    """
    Admin only: export all database tables into a versioned JSON backup snapshot.
    Pass ?download=true to receive a downloadable .json file attachment.
    """
    exported_at = now_ist()
    data: Dict[str, List[Dict[str, Any]]] = {}
    counts: Dict[str, int] = {}

    for table_name, model_cls in BACKUP_TABLES:
        cols = model_cls.__table__.columns
        order_col = cols["created_at"] if "created_at" in cols else cols["id"]
        result = await db.execute(select(model_cls).order_by(order_col.asc()))
        rows = result.scalars().all()
        serialized = [_serialize_row(model_cls, r) for r in rows]
        data[table_name] = serialized
        counts[table_name] = len(serialized)

    payload = {
        "backup_version": 1,
        "app": "GA STOCK",
        "exported_at": exported_at.isoformat(),
        "exported_by": admin.username,
        "total_records": sum(counts.values()),
        "counts": counts,
        "data": data,
    }

    db.add(
        AuditLog(
            user_id=admin.id,
            action="BACKUP_EXPORTED",
            entity_type="system_backup",
            entity_id="full",
            details={"total_records": payload["total_records"], "counts": counts},
        )
    )
    await db.commit()

    if download:
        filename = f"ga-stock-backup-{exported_at.strftime('%Y-%m-%d_%H-%M-%S')}.json"
        return Response(
            content=json.dumps(payload, indent=2),
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    return payload


@router.post("/restore")
async def restore_from_json_payload(
    req: RestoreRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Dict[str, Any]:
    """
    Admin only: restore all database tables from a pasted or parsed JSON backup payload.
    mode='replace' wipes existing records and restores the exact snapshot atomically.
    mode='merge' inserts only non-conflicting records while preserving existing data.
    """
    prepared = _validate_and_prepare_backup(req.backup, req.mode, admin_id=admin.id)
    try:
        return await _execute_restore(
            db=db,
            admin=admin,
            prepared=prepared,
            mode=req.mode,
            source_exported_at=str(req.backup.get("exported_at")) if req.backup.get("exported_at") else None,
        )
    except HTTPException:
        raise
    except IntegrityError as exc:
        await db.rollback()
        orig_msg = str(getattr(exc, "orig", exc))
        logger.error(f"Restore failed with IntegrityError: {orig_msg}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Database constraint violation during restore: {orig_msg}",
        ) from exc
    except Exception as exc:
        await db.rollback()
        logger.error(f"Restore failed: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Restore failed: {exc}",
        ) from exc


@router.post("/restore-file")
async def restore_from_uploaded_file(
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    file: UploadFile = File(...),
    mode: Literal["replace", "merge"] = Form("replace"),
) -> Dict[str, Any]:
    """
    Admin only: restore database from an uploaded .json backup file.
    """
    raw_bytes = await file.read()
    try:
        backup_payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid JSON backup file: {exc}",
        ) from exc

    prepared = _validate_and_prepare_backup(backup_payload, mode, admin_id=admin.id)
    try:
        return await _execute_restore(
            db=db,
            admin=admin,
            prepared=prepared,
            mode=mode,
            source_exported_at=str(backup_payload.get("exported_at")) if isinstance(backup_payload, dict) and backup_payload.get("exported_at") else None,
        )
    except HTTPException:
        raise
    except IntegrityError as exc:
        await db.rollback()
        orig_msg = str(getattr(exc, "orig", exc))
        logger.error(f"Restore-file failed with IntegrityError: {orig_msg}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Database constraint violation during restore: {orig_msg}",
        ) from exc
    except Exception as exc:
        await db.rollback()
        logger.error(f"Restore-file failed: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Restore failed: {exc}",
        ) from exc

