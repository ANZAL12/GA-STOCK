"""Fix phantom +1 stock from prior unmatched outward serial deletions

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-24 13:36:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0015'
down_revision: Union[str, None] = '0014'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()

    # 1. Remove phantom +1 carried from deleting unmatched recorded-only outward serial
    #    on Carrier 12k INDUS GXI ALPHA (merged into CARRIER 12K INDUS GXI ALPHA HYBRIDJET INV AC 3*)
    conn.execute(sa.text("""
        UPDATE products
        SET current_stock_qty = current_stock_qty - 1
        WHERE id = 'ba6ef9f3-15da-47a6-b3c0-9353d38dbfdd'
          AND opening_stock_qty = 0
          AND current_stock_qty = (
              SELECT (COUNT(*) / 2) + 1
              FROM serial_numbers sn
              WHERE sn.product_id = products.id
                AND sn.status = 'available'
          );
    """))

    # 2. Remove phantom +1 from deleting unmatched recorded-only outward serial on HRF-2901 IERBA-P:REF/HAIER/240L
    conn.execute(sa.text("""
        UPDATE products
        SET current_stock_qty = 0
        WHERE id = '090a15be-19d8-473a-b4e1-8a98dfba95c4'
          AND opening_stock_qty = 0
          AND current_stock_qty = 1
          AND NOT EXISTS (
              SELECT 1
              FROM serial_numbers sn
              WHERE sn.product_id = products.id
                AND sn.status = 'available'
          );
    """))


def downgrade() -> None:
    pass
