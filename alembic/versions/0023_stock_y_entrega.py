"""historial de stock y días de entrega del proveedor

- `movimientos_stock`: historial de cambios de stock. Se crea un movimiento
  "inicial" por producto con su stock actual. En los productos agotados se usa
  la fecha de su última venta, que es cuando (aproximadamente) se acabaron.
- `proveedores.dias_entrega`: días que tarda en llegar un pedido (7 por defecto).

Revision ID: 0023_stock_y_entrega
Revises: 0022_corregir_fechas
Create Date: 2026-12-11 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0023_stock_y_entrega"
down_revision: Union[str, None] = "0022_corregir_fechas"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "proveedores",
        sa.Column("dias_entrega", sa.Integer(), nullable=False, server_default="7"),
    )
    op.create_table(
        "movimientos_stock",
        sa.Column("id", sa.Integer(), primary_key=True, index=True),
        sa.Column("producto_id", sa.Integer(), sa.ForeignKey("productos.id"), nullable=False),
        sa.Column("tipo", sa.String(length=20), nullable=False),
        sa.Column("cantidad", sa.Integer(), nullable=False),
        sa.Column("stock_resultante", sa.Integer(), nullable=False),
        sa.Column("venta_id", sa.Integer(), sa.ForeignKey("ventas.id"), nullable=True),
        sa.Column("nota", sa.String(length=255), nullable=True),
        sa.Column(
            "fecha", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
    )
    for columna in ("producto_id", "venta_id", "fecha"):
        op.create_index(
            op.f(f"ix_movimientos_stock_{columna}"), "movimientos_stock", [columna]
        )
    op.execute(
        """
        INSERT INTO movimientos_stock
            (producto_id, tipo, cantidad, stock_resultante, nota, fecha)
        SELECT p.id, 'inicial', p.stock, p.stock, 'Inicio del historial',
            CASE WHEN p.stock = 0 THEN COALESCE(
                (SELECT MAX(v.fecha) FROM detalle_venta d
                 JOIN ventas v ON v.id = d.venta_id
                 WHERE d.producto_id = p.id AND v.anulada = 0),
                CURRENT_TIMESTAMP)
            ELSE CURRENT_TIMESTAMP END
        FROM productos p
        """
    )


def downgrade() -> None:
    op.drop_table("movimientos_stock")
    op.drop_column("proveedores", "dias_entrega")
