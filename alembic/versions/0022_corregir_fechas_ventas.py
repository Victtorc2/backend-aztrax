"""corregir la fecha de ventas nocturnas

Al enviar la fecha de la boleta, se guardaba el DÍA de Perú con la HORA en UTC.
Entre las 19:00 y las 23:59 de Perú ya es el día siguiente en UTC, así que esas
ventas quedaron un día antes de lo debido. El código ya guarda UTC real; esta
migración arregla lo anterior.

Solo se corrige lo que es seguro: ventas entre las 00:00 y las 04:59 UTC cuya
fecha es ANTERIOR a la de una venta con id menor. Con la hora puesta por la base
de datos eso es imposible (siempre avanza), así que necesariamente se guardaron
con el error. La fecha original queda en `ventas_fecha_original`, y downgrade la
restaura.

Revision ID: 0022_corregir_fechas
Revises: 0021_ajustes_saldo
Create Date: 2026-12-11 00:00:00.000000
"""
from datetime import timedelta
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0022_corregir_fechas"
down_revision: Union[str, None] = "0021_ajustes_saldo"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ventas = sa.table(
    "ventas", sa.column("id", sa.Integer), sa.column("fecha", sa.DateTime(timezone=True))
)
originales = sa.table(
    "ventas_fecha_original",
    sa.column("venta_id", sa.Integer),
    sa.column("fecha", sa.DateTime(timezone=True)),
)


def ventas_por_corregir(filas) -> list:
    """(id, fecha) de las ventas mal fechadas; `filas` va ordenado por id."""
    resultado, maxima = [], None
    for venta_id, fecha in filas:
        if maxima is not None and fecha < maxima and fecha.hour < 5:
            resultado.append((venta_id, fecha))
        maxima = fecha if maxima is None else max(maxima, fecha)
    return resultado


def upgrade() -> None:
    op.create_table(
        "ventas_fecha_original",
        sa.Column(
            "venta_id", sa.Integer(), sa.ForeignKey("ventas.id"),
            primary_key=True, autoincrement=False,
        ),
        sa.Column("fecha", sa.DateTime(timezone=True), nullable=False),
    )
    if op.get_context().as_sql:
        return  # modo --sql: no hay datos que leer
    db = op.get_bind()
    malas = ventas_por_corregir(
        db.execute(sa.select(ventas.c.id, ventas.c.fecha).order_by(ventas.c.id)).all()
    )
    for venta_id, fecha in malas:
        db.execute(originales.insert().values(venta_id=venta_id, fecha=fecha))
        db.execute(
            ventas.update().where(ventas.c.id == venta_id)
            .values(fecha=fecha + timedelta(days=1))
        )
    print(f"Ventas nocturnas con fecha corregida: {len(malas)}")


def downgrade() -> None:
    db = op.get_bind()
    for venta_id, fecha in db.execute(
        sa.select(originales.c.venta_id, originales.c.fecha)
    ).all():
        db.execute(ventas.update().where(ventas.c.id == venta_id).values(fecha=fecha))
    op.drop_table("ventas_fecha_original")
