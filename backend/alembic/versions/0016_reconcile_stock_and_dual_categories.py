"""Reconcile dual-serial AC categories, phantom outward deletes, and tracked stock counts

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-24 13:40:00
"""
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa


revision: str = '0016'
down_revision: Union[str, None] = '0015'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    # 1. Remove phantom +1 on AC CARRIER 18K INDUS GXI ALPHA HYBRIDJET 1.5 TON 3*
    #    from deleted unmatched recorded-only outward line (510057520267004863 on 2026-12-22)
    conn.execute(sa.text("""
        UPDATE products
        SET current_stock_qty = current_stock_qty - 1
        WHERE id = '67303761-7b54-48c5-8f2a-3898a2a33a48'
          AND current_stock_qty = 4
          AND EXISTS (
              SELECT 1 FROM audit_log
              WHERE action = 'SERIAL_DELETED'
                AND entity_type = 'outward_line'
                AND entity_id = 'f225ca11-6c9e-47a0-8305-bc00dd56874f'
          );
    """))

    # 2. Ensure Dual-Serial categories exist for CARRIER and MIDEA ACs that have indoor/outdoor serials
    carrier_dual_id = conn.execute(sa.text(
        "SELECT id FROM categories WHERE LOWER(name) = 'carrier (dual)' LIMIT 1"
    )).scalar()
    if not carrier_dual_id:
        carrier_dual_id = str(uuid.uuid4())
        conn.execute(sa.text("""
            INSERT INTO categories (id, name, has_dual_serial, is_active, source, created_at, updated_at)
            VALUES (:id, 'CARRIER (Dual)', TRUE, TRUE, 'SYSTEM', NOW(), NOW())
        """), {"id": carrier_dual_id})

    midea_dual_id = conn.execute(sa.text(
        "SELECT id FROM categories WHERE LOWER(name) = 'midea (dual)' LIMIT 1"
    )).scalar()
    if not midea_dual_id:
        midea_dual_id = str(uuid.uuid4())
        conn.execute(sa.text("""
            INSERT INTO categories (id, name, has_dual_serial, is_active, source, created_at, updated_at)
            VALUES (:id, 'MIDEA (Dual)', TRUE, TRUE, 'SYSTEM', NOW(), NOW())
        """), {"id": midea_dual_id})

    conn.execute(sa.text("""
        UPDATE products
        SET category_id = :cat_id
        WHERE id = '08985fd4-89c0-4c07-8505-3aaa94868598'
    """), {"cat_id": str(carrier_dual_id)})

    conn.execute(sa.text("""
        UPDATE products
        SET category_id = :cat_id
        WHERE id IN (
            '9a553aef-5fc0-4d40-89c2-d774768347f4',
            'cb35664a-9f75-4130-a105-1a205e5c90f3'
        )
    """), {"cat_id": str(midea_dual_id)})

    # 3. Fix ASGG30CEAC.B 2.5 T INV AC 4* double-counted single-serial imports (2 -> 1 for 1 indoor + 1 outdoor pair)
    conn.execute(sa.text("""
        UPDATE products
        SET current_stock_qty = 1
        WHERE id = '6593ccaa-479d-49c0-88bf-88536617dcf3'
          AND opening_stock_qty = 0
          AND current_stock_qty = 2
          AND (
              SELECT COUNT(*) FROM serial_numbers sn
              WHERE sn.product_id = products.id AND sn.status = 'available'
          ) = 2;
    """))

    # 4. Ensure every product with opening_stock_qty = 0 reflects at least its real available serial unit count
    #    (fixes items where early Oct/Nov unmatched outward dispatches subtracted below available scanned units,
    #     and odd-batch dual imports like ASGG 18 CNWA-B 1.5T INV AC 3* going 8 -> 10)
    conn.execute(sa.text("""
        UPDATE products p
        SET current_stock_qty = expected_units
        FROM (
            SELECT
                pr.id,
                CASE
                    WHEN c.has_dual_serial THEN COUNT(sn.id) / 2
                    ELSE COUNT(sn.id)
                END AS expected_units
            FROM products pr
            JOIN categories c ON pr.category_id = c.id
            JOIN serial_numbers sn ON sn.product_id = pr.id AND sn.status = 'available'
            WHERE pr.opening_stock_qty = 0
            GROUP BY pr.id, c.has_dual_serial
        ) sub
        WHERE p.id = sub.id
          AND p.opening_stock_qty = 0
          AND p.current_stock_qty < sub.expected_units;
    """))


def downgrade() -> None:
    pass
