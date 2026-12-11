"""
Modelo ORM del historial de stock: tabla `movimientos_stock`.

Cada fila es un cambio en el stock de un producto, con la cantidad (positiva si
entra, negativa si sale) y el stock que quedó. Permite saber cuándo llegó
mercadería y durante cuántos días un producto estuvo agotado, dato necesario
para medir bien qué tan rápido se vende.
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class MovimientoStock(Base):
    """Un cambio en el stock de un producto."""

    __tablename__ = "movimientos_stock"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    producto_id: Mapped[int] = mapped_column(
        ForeignKey("productos.id"), index=True, nullable=False
    )

    # Ver TipoMovimientoStock: inicial, entrada, ajuste, venta, edicion, anulacion.
    tipo: Mapped[str] = mapped_column(String(20), nullable=False)

    # Con signo: positivo entra, negativo sale.
    cantidad: Mapped[int] = mapped_column(Integer, nullable=False)
    stock_resultante: Mapped[int] = mapped_column(Integer, nullable=False)

    # Venta que originó el cambio, cuando aplica.
    venta_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("ventas.id"), index=True, nullable=True
    )
    nota: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # UTC, gestionada por la BD.
    fecha: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True, nullable=False
    )

    def __repr__(self) -> str:  # pragma: no cover - solo depuración
        return (
            f"<MovimientoStock producto_id={self.producto_id} tipo={self.tipo!r} "
            f"cantidad={self.cantidad} queda={self.stock_resultante}>"
        )
