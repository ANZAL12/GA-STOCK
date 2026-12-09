import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from app.main import app
from app.database import AsyncSessionLocal
from app.models.enums import UserRole
from app.models.user import User
from app.core.security import get_password_hash
from sqlalchemy import select, delete
from app.models.category import Category
from app.models.product import Product
from app.models.serial import SerialNumber
from app.models.history import SerialHistory
from app.models.inward import InwardBatch, InwardLine
from app.models.outward import OutwardBatch, OutwardLine


async def _cleanup_test_entities(product_ids: list[uuid.UUID], category_ids: list[uuid.UUID]) -> None:
    """Remove synthetic test products, categories, batches, and serials after test completion."""
    if not product_ids and not category_ids:
        return
    async with AsyncSessionLocal() as db:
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


async def ensure_staff_user():
    async with AsyncSessionLocal() as session:
        res = await session.execute(select(User).where(User.username == "staff_test"))
        staff = res.scalar_one_or_none()
        if not staff:
            staff = User(
                username="staff_test",
                full_name="Godown Staff",
                password_hash=get_password_hash("Staff@12345"),
                role=UserRole.staff,
                is_active=True,
            )
            session.add(staff)
            await session.commit()


@pytest.mark.asyncio
async def test_products_and_categories_flow():
    await ensure_staff_user()
    run_id = uuid.uuid4().hex[:6]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Login as Admin
        admin_res = await client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@12345"})
        assert admin_res.status_code == 200
        admin_token = admin_res.json()["access_token"]
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        # 2. Login as Staff
        staff_res = await client.post("/api/v1/auth/login", json={"username": "staff_test", "password": "Staff@12345"})
        assert staff_res.status_code == 200
        staff_token = staff_res.json()["access_token"]
        staff_headers = {"Authorization": f"Bearer {staff_token}"}

        # 3. List categories (both staff and admin can view)
        res = await client.get("/api/v1/categories", headers=staff_headers)
        assert res.status_code == 200
        cats = res.json()
        assert len(cats) >= 1
        first_cat = cats[0]
        assert first_cat["product_count"] >= 0

        # 4. Staff can create category (both staff and admin can create categories)
        res = await client.post("/api/v1/categories", json={"name": f"Audio-{run_id}"}, headers=staff_headers)
        assert res.status_code == 201
        staff_cat_id = res.json()["id"]

        # Staff cannot update or delete category (403 Forbidden)
        res_put = await client.put(f"/api/v1/categories/{staff_cat_id}", json={"name": f"Audio2-{run_id}"}, headers=staff_headers)
        assert res_put.status_code == 403
        res_del = await client.delete(f"/api/v1/categories/{staff_cat_id}", headers=staff_headers)
        assert res_del.status_code == 403

        # 5. Admin can create category
        cat_name = f"Microwave-{run_id}"
        res = await client.post("/api/v1/categories", json={"name": cat_name}, headers=admin_headers)
        assert res.status_code == 201
        new_cat = res.json()
        new_cat_id = new_cat["id"]

        # 6. Admin can update category
        updated_cat_name = f"Ovens-{run_id}"
        res = await client.put(f"/api/v1/categories/{new_cat_id}", json={"name": updated_cat_name}, headers=admin_headers)
        assert res.status_code == 200
        assert res.json()["name"] == updated_cat_name

        # 7. Staff can list products and search
        res = await client.get("/api/v1/products?limit=5", headers=staff_headers)
        assert res.status_code == 200
        search_res = res.json()
        assert len(search_res) >= 1

        # 8. Staff cannot bulk create products (403 Forbidden)
        res_bulk = await client.post("/api/v1/products/bulk", json={
            "category_id": first_cat["id"],
            "brand": "Sony",
            "models": ["KD-TEST"]
        }, headers=staff_headers)
        assert res_bulk.status_code == 403

        # 9. Admin creates product
        res = await client.post("/api/v1/products", json={
            "name": f"Sony TV {run_id}",
            "category_id": first_cat["id"],
            "brand": "Sony",
            "model": f"KD-{run_id}",
            "size_capacity": "55 inch",
            "sku": f"SONY-{run_id}",
            "opening_stock_qty": 5
        }, headers=admin_headers)
        assert res.status_code == 201
        created_prod = res.json()
        assert created_prod["opening_stock_qty"] == 5
        assert created_prod["current_stock_qty"] == 5
        assert created_prod["has_had_inward"] is False
        assert created_prod["out_of_stock_reminder"] is False
        assert "5 in stock" in created_prod["stock_status_label"]
        prod_id = created_prod["id"]

        # Staff cannot update or delete this product (403 Forbidden)
        res_staff_put = await client.put(f"/api/v1/products/{prod_id}", json={"opening_stock_qty": 10}, headers=staff_headers)
        assert res_staff_put.status_code == 403
        res_staff_del = await client.delete(f"/api/v1/products/{prod_id}", headers=staff_headers)
        assert res_staff_del.status_code == 403

        # 10. Admin updates product
        res = await client.put(f"/api/v1/products/{prod_id}", json={
            "description": "4K Ultra HD Smart LED Google TV",
            "opening_stock_qty": 7
        }, headers=admin_headers)
        assert res.status_code == 200
        updated_prod = res.json()
        assert updated_prod["current_stock_qty"] == 7
        assert updated_prod["description"] == "4K Ultra HD Smart LED Google TV"

        # 11. Admin deactivates product (soft delete)
        res = await client.delete(f"/api/v1/products/{prod_id}", headers=admin_headers)
        assert res.status_code == 200
        assert res.json()["is_active"] is False

        # 12. Deactivated product does not appear in active search
        res = await client.get("/api/v1/products?is_active=true", headers=staff_headers)
        active_ids = [p["id"] for p in res.json()]
        assert prod_id not in active_ids

        # 13. Admin deactivates category
        res = await client.delete(f"/api/v1/categories/{new_cat_id}", headers=admin_headers)
        assert res.status_code == 200
        assert res.json()["is_active"] is False


@pytest.mark.asyncio
async def test_product_dispatched_qty_includes_matched_and_recorded_and_halves_dual():
    await ensure_staff_user()
    run_id = uuid.uuid4().hex[:6]
    created_product_ids: list[uuid.UUID] = []
    created_category_ids: list[uuid.UUID] = []

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            admin_res = await client.post("/api/v1/auth/login", json={"username": "admin", "password": "Admin@12345"})
            assert admin_res.status_code == 200
            admin_headers = {"Authorization": f"Bearer {admin_res.json()['access_token']}"}

            shop_res = await client.get("/api/v1/shops?limit=5", headers=admin_headers)
            assert shop_res.status_code == 200
            shop_id = shop_res.json()[0]["id"]

            # 1. Single-serial category & product
            single_cat_res = await client.post(
                "/api/v1/categories",
                json={"name": f"SingleDisp-{run_id}", "has_dual_serial": False},
                headers=admin_headers,
            )
            assert single_cat_res.status_code == 201
            single_cat_id = single_cat_res.json()["id"]
            created_category_ids.append(uuid.UUID(single_cat_id))

            single_prod_res = await client.post(
                "/api/v1/products",
                json={
                    "name": f"Single TV {run_id}",
                    "category_id": single_cat_id,
                    "brand": "LG",
                    "model": f"STV-{run_id}",
                    "opening_stock_qty": 5,
                },
                headers=admin_headers,
            )
            assert single_prod_res.status_code == 201
            single_prod_id = single_prod_res.json()["id"]
            created_product_ids.append(uuid.UUID(single_prod_id))
            assert single_prod_res.json()["dispatched_qty"] == 0

            # Inward 2 serials: 1 matched for own product, 1 for cross-product model-mismatch test
            inw_single = await client.post(
                "/api/v1/inward/batches",
                json={
                    "product_id": single_prod_id,
                    "invoice_reference": f"INVS-{run_id}",
                    "serials": [f"SN-S1-{run_id}", f"MM-SRC-{run_id}"],
                },
                headers=admin_headers,
            )
            assert inw_single.status_code == 201

            bill_s1 = f"BILLS1-{run_id}"
            disp_s1 = await client.post(
                "/api/v1/outward/batches",
                json={
                    "shop_id": shop_id,
                    "product_id": single_prod_id,
                    "bill_number": bill_s1,
                    "serials": [
                        {"serial_number": f"SN-S1-{run_id}"},
                        {"serial_number": f"REC-S2-{run_id}"},
                    ],
                },
                headers=admin_headers,
            )
            assert disp_s1.status_code == 201

            bill_s2 = f"BILLS2-{run_id}"
            disp_s2 = await client.post(
                "/api/v1/outward/batches",
                json={
                    "shop_id": shop_id,
                    "product_id": single_prod_id,
                    "bill_number": bill_s2,
                    "serials": [{"serial_number": f"REC-S3-{run_id}"}],
                },
                headers=admin_headers,
            )
            assert disp_s2.status_code == 201

            # Single-serial dispatched_qty = 3 (1 matched + 2 recorded-only)
            get_single = await client.get(f"/api/v1/products/{single_prod_id}", headers=admin_headers)
            assert get_single.status_code == 200
            assert get_single.json()["dispatched_qty"] == 3

            # Cancel bill_s2 -> dispatched_qty drops to 2 and /serials excludes REC-S3
            del_s2 = await client.delete(f"/api/v1/outward/bills/{bill_s2}", headers=admin_headers)
            assert del_s2.status_code == 200

            list_res = await client.get(f"/api/v1/products?q=STV-{run_id}", headers=admin_headers)
            assert list_res.status_code == 200
            matched_item = next(p for p in list_res.json() if p["id"] == single_prod_id)
            assert matched_item["dispatched_qty"] == 2

            serials_single = await client.get(f"/api/v1/products/{single_prod_id}/serials", headers=admin_headers)
            assert serials_single.status_code == 200
            dispatched_single_serials = [s["serial_number"] for s in serials_single.json() if s["status"] == "dispatched"]
            assert sorted(dispatched_single_serials) == sorted([f"SN-S1-{run_id}", f"REC-S2-{run_id}"])

            # Cross-product model mismatch: dispatch MM-SRC-{run_id} under a second product
            mm_prod_res = await client.post(
                "/api/v1/products",
                json={
                    "name": f"Mismatch Target {run_id}",
                    "category_id": single_cat_id,
                    "brand": "LG",
                    "model": f"MMT-{run_id}",
                    "opening_stock_qty": 2,
                },
                headers=admin_headers,
            )
            assert mm_prod_res.status_code == 201
            mm_prod_id = mm_prod_res.json()["id"]
            created_product_ids.append(uuid.UUID(mm_prod_id))

            disp_mm = await client.post(
                "/api/v1/outward/batches",
                json={
                    "shop_id": shop_id,
                    "product_id": mm_prod_id,
                    "bill_number": f"BILLMM-{run_id}",
                    "serials": [{"serial_number": f"MM-SRC-{run_id}", "confirmed_warning": True}],
                },
                headers=admin_headers,
            )
            assert disp_mm.status_code == 201

            get_mm = await client.get(f"/api/v1/products/{mm_prod_id}", headers=admin_headers)
            assert get_mm.status_code == 200
            assert get_mm.json()["dispatched_qty"] == 1

            serials_mm = await client.get(f"/api/v1/products/{mm_prod_id}/serials", headers=admin_headers)
            assert serials_mm.status_code == 200
            assert len(serials_mm.json()) == 1
            assert serials_mm.json()[0]["serial_number"] == f"MM-SRC-{run_id}"
            assert serials_mm.json()[0]["status"] == "dispatched"
            assert serials_mm.json()[0]["status_label"] == "Model mismatch"

            # 2. Dual-serial category & product (indoor + outdoor = 1 unit -> half raw lines)
            dual_cat_res = await client.post(
                "/api/v1/categories",
                json={"name": f"DualDisp-{run_id}", "has_dual_serial": True},
                headers=admin_headers,
            )
            assert dual_cat_res.status_code == 201
            dual_cat_id = dual_cat_res.json()["id"]
            created_category_ids.append(uuid.UUID(dual_cat_id))

            dual_prod_res = await client.post(
                "/api/v1/products",
                json={
                    "name": f"Dual AC {run_id}",
                    "category_id": dual_cat_id,
                    "brand": "Daikin",
                    "model": f"DAC-{run_id}",
                    "opening_stock_qty": 4,
                },
                headers=admin_headers,
            )
            assert dual_prod_res.status_code == 201
            dual_prod_id = dual_prod_res.json()["id"]
            created_product_ids.append(uuid.UUID(dual_prod_id))

            # Inward 1 dual pair (indoor + outdoor), then dispatch 1 matched pair + 1 recorded-only pair (= 4 lines = 2 units)
            inw_dual = await client.post(
                "/api/v1/inward/batches",
                json={
                    "product_id": dual_prod_id,
                    "invoice_reference": f"INVD-{run_id}",
                    "serials": [f"IN-1-{run_id}", f"OUT-1-{run_id}"],
                    "unit_types": {f"IN-1-{run_id}": "indoor", f"OUT-1-{run_id}": "outdoor"},
                },
                headers=admin_headers,
            )
            assert inw_dual.status_code == 201

            bill_d1 = f"BILLD1-{run_id}"
            disp_d1 = await client.post(
                "/api/v1/outward/batches",
                json={
                    "shop_id": shop_id,
                    "product_id": dual_prod_id,
                    "bill_number": bill_d1,
                    "serials": [
                        {"serial_number": f"IN-1-{run_id}", "unit_type": "indoor"},
                        {"serial_number": f"OUT-1-{run_id}", "unit_type": "outdoor"},
                        {"serial_number": f"IN-2-{run_id}", "unit_type": "indoor"},
                        {"serial_number": f"OUT-2-{run_id}", "unit_type": "outdoor"},
                    ],
                },
                headers=admin_headers,
            )
            assert disp_d1.status_code == 201

            get_dual = await client.get(f"/api/v1/products/{dual_prod_id}", headers=admin_headers)
            assert get_dual.status_code == 200
            assert get_dual.json()["has_dual_serial"] is True
            assert get_dual.json()["dispatched_qty"] == 2

            serials_dual = await client.get(f"/api/v1/products/{dual_prod_id}/serials", headers=admin_headers)
            assert serials_dual.status_code == 200
            assert len(serials_dual.json()) == 4
    finally:
        await _cleanup_test_entities(created_product_ids, created_category_ids)
