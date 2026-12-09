import uuid
from datetime import date, datetime, timedelta, timezone
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.main import app
from app.models.audit import AuditLog
from app.models.category import Category
from app.models.history import SerialHistory
from app.models.inward import InwardBatch, InwardLine
from app.models.outward import OutwardBatch, OutwardLine
from app.models.product import Product
from app.models.return_ import Return
from app.models.serial import SerialNumber


async def _cleanup(
    product_ids: list[uuid.UUID],
    category_ids: list[uuid.UUID],
    audit_entity_ids: list[str],
) -> None:
    if not product_ids and not category_ids and not audit_entity_ids:
        return
    async with AsyncSessionLocal() as db:
        if audit_entity_ids:
            await db.execute(delete(AuditLog).where(AuditLog.entity_id.in_(audit_entity_ids)))
        if product_ids:
            sn_ids = (
                await db.execute(select(SerialNumber.id).where(SerialNumber.product_id.in_(product_ids)))
            ).scalars().all()
            out_batch_ids = (
                await db.execute(select(OutwardBatch.id).where(OutwardBatch.product_id.in_(product_ids)))
            ).scalars().all()
            inw_batch_ids = (
                await db.execute(select(InwardBatch.id).where(InwardBatch.product_id.in_(product_ids)))
            ).scalars().all()

            await db.execute(delete(Return).where(Return.product_id.in_(product_ids)))
            if sn_ids:
                await db.execute(delete(SerialHistory).where(SerialHistory.serial_number_id.in_(sn_ids)))
            if out_batch_ids:
                await db.execute(delete(SerialHistory).where(SerialHistory.outward_batch_id.in_(out_batch_ids)))
            if inw_batch_ids:
                await db.execute(delete(SerialHistory).where(SerialHistory.inward_batch_id.in_(inw_batch_ids)))

            await db.execute(delete(OutwardLine).where(OutwardLine.product_id.in_(product_ids)))
            if out_batch_ids:
                await db.execute(delete(OutwardBatch).where(OutwardBatch.id.in_(out_batch_ids)))
            if inw_batch_ids:
                await db.execute(delete(InwardLine).where(InwardLine.batch_id.in_(inw_batch_ids)))
                await db.execute(delete(InwardBatch).where(InwardBatch.id.in_(inw_batch_ids)))
            await db.execute(delete(SerialNumber).where(SerialNumber.product_id.in_(product_ids)))
            await db.execute(delete(Product).where(Product.id.in_(product_ids)))
        if category_ids:
            await db.execute(delete(Category).where(Category.id.in_(category_ids)))
        await db.commit()


@pytest.mark.asyncio
async def test_offline_timestamps_preserved_for_inward_outward_and_returns():
    run_id = uuid.uuid4().hex[:6]
    created_product_ids: list[uuid.UUID] = []
    created_category_ids: list[uuid.UUID] = []
    audit_entity_ids: list[str] = []

    past_inward_dt = datetime(2026, 12, 5, 9, 15, 30, tzinfo=timezone.utc)
    past_outward_dt = datetime(2026, 12, 6, 14, 42, 10, tzinfo=timezone.utc)
    past_return_dt = datetime(2026, 12, 7, 17, 5, 0, tzinfo=timezone.utc)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login_res = await client.post(
                "/api/v1/auth/login", json={"username": "admin", "password": "Admin@12345"}
            )
            assert login_res.status_code == 200
            headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

            shop_res = await client.get("/api/v1/shops?limit=5", headers=headers)
            assert shop_res.status_code == 200
            shop_id = shop_res.json()[0]["id"]

            cat_res = await client.post(
                "/api/v1/categories",
                json={"name": f"OfflineTs-{run_id}", "has_dual_serial": False},
                headers=headers,
            )
            assert cat_res.status_code == 201
            cat_id = cat_res.json()["id"]
            created_category_ids.append(uuid.UUID(cat_id))

            prod_res = await client.post(
                "/api/v1/products",
                json={
                    "name": f"OfflineTV {run_id}",
                    "category_id": cat_id,
                    "brand": "LG",
                    "model": f"OTV-{run_id}",
                    "opening_stock_qty": 0,
                },
                headers=headers,
            )
            assert prod_res.status_code == 201
            prod_id = prod_res.json()["id"]
            created_product_ids.append(uuid.UUID(prod_id))

            # 1. Offline Inward Multi-Batch (stock_in)
            sn_matched = f"OFF-M-{run_id}"
            inw_res = await client.post(
                "/api/v1/inward/multi-batch",
                json={
                    "items": [{"product_id": prod_id, "inward_type": "stock_in", "serials": [sn_matched]}],
                    "transaction_date": "2026-12-05",
                    "created_at": past_inward_dt.isoformat(),
                    "remarks": "Offline inward test",
                },
                headers=headers,
            )
            assert inw_res.status_code == 201
            inw_batch = inw_res.json()["batches"][0]
            assert inw_batch["transaction_date"] == "2026-12-05"
            assert datetime.fromisoformat(inw_batch["created_at"]) == past_inward_dt
            audit_entity_ids.append(inw_batch["id"])

            # 2. Offline Outward Multi-Batch (1 matched + 1 recorded-only)
            sn_rec = f"OFF-R-{run_id}"
            out_res = await client.post(
                "/api/v1/outward/multi-batch",
                json={
                    "shop_id": shop_id,
                    "bill_number": f"OFFBILL-{run_id}",
                    "transaction_date": "2026-12-06",
                    "created_at": past_outward_dt.isoformat(),
                    "items": [
                        {
                            "product_id": prod_id,
                            "serials": [
                                {"serial_number": sn_matched, "confirmed_warning": True},
                                {"serial_number": sn_rec, "confirmed_warning": True},
                            ],
                        }
                    ],
                },
                headers=headers,
            )
            assert out_res.status_code == 201
            out_batch = out_res.json()["batches"][0]
            assert out_batch["transaction_date"] == "2026-12-06"
            assert datetime.fromisoformat(out_batch["created_at"]) == past_outward_dt
            audit_entity_ids.append(out_batch["id"])

            # 3. Offline Inward Return (via inward multi-batch with inward_type="return")
            ret_inw_res = await client.post(
                "/api/v1/inward/multi-batch",
                json={
                    "items": [{"product_id": prod_id, "inward_type": "return", "serials": [sn_matched]}],
                    "transaction_date": "2026-12-07",
                    "created_at": past_return_dt.isoformat(),
                    "remarks": "Offline customer return",
                },
                headers=headers,
            )
            assert ret_inw_res.status_code == 201
            ret_batch = ret_inw_res.json()["batches"][0]
            assert ret_batch["transaction_date"] == "2026-12-07"
            assert datetime.fromisoformat(ret_batch["created_at"]) == past_return_dt
            audit_entity_ids.append(ret_batch["id"])

            # 4. Offline Direct Return endpoint (/returns)
            sn_dir_ret = f"OFF-RET2-{run_id}"
            dir_ret_res = await client.post(
                "/api/v1/returns",
                json={
                    "serial_number": sn_dir_ret,
                    "product_id": prod_id,
                    "shop_id": shop_id,
                    "return_date": "2026-12-07",
                    "created_at": past_return_dt.isoformat(),
                    "reason": "Defective fan",
                },
                headers=headers,
            )
            assert dir_ret_res.status_code == 201
            dir_ret_data = dir_ret_res.json()
            assert dir_ret_data["return_date"] == "2026-12-07"
            assert datetime.fromisoformat(dir_ret_data["created_at"]) == past_return_dt
            audit_entity_ids.append(dir_ret_data["id"])

            # Verify OutwardLine and SerialHistory in PostgreSQL carry the exact offline created_at timestamps
            async with AsyncSessionLocal() as db:
                out_lines = (
                    await db.execute(select(OutwardLine).where(OutwardLine.batch_id == uuid.UUID(out_batch["id"])))
                ).scalars().all()
                assert len(out_lines) == 2
                for ol in out_lines:
                    assert ol.transaction_date == date(2026, 12, 6)
                    assert ol.created_at == past_outward_dt

                hist_rows = (
                    await db.execute(
                        select(SerialHistory).where(
                            SerialHistory.outward_batch_id == uuid.UUID(out_batch["id"])
                        )
                    )
                ).scalars().all()
                assert len(hist_rows) == 2
                for hr in hist_rows:
                    assert hr.created_at == past_outward_dt

                inw_hist = (
                    await db.execute(
                        select(SerialHistory).where(
                            SerialHistory.inward_batch_id == uuid.UUID(ret_batch["id"])
                        )
                    )
                ).scalars().all()
                assert len(inw_hist) == 1
                assert inw_hist[0].created_at == past_return_dt
    finally:
        await _cleanup(created_product_ids, created_category_ids, audit_entity_ids)
