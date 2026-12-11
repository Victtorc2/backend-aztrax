"""
Servicio de stock.

TODO cambio de stock pasa por `aplicar`, que recalcula el estado del producto y
deja constancia en `movimientos_stock`. Así el historial siempre cuadra con el
stock real.
"""

from typing import Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import ProductoNotFoundError
from app.models.movimiento_stock import MovimientoStock
from app.models.producto import Producto
from app.schemas.stock import AccionStock, StockCambio, TipoMovimientoStock
from app.utils.productos import calculate_stock_status


class StockService:
    """Cambios de stock con historial."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def aplicar(
        self,
        producto: Producto,
        delta: int,
        tipo: TipoMovimientoStock,
        venta_id: Optional[int] = None,
        nota: Optional[str] = None,
    ) -> None:
        """Suma `delta` al stock y lo registra. NO hace commit."""
        producto.stock += delta
        producto.estado = calculate_stock_status(producto.stock, producto.stock_minimo)
        self.registrar(producto, delta, tipo, venta_id, nota)

    def registrar(
        self,
        producto: Producto,
        delta: int,
        tipo: TipoMovimientoStock,
        venta_id: Optional[int] = None,
        nota: Optional[str] = None,
    ) -> None:
        """Anota un cambio ya aplicado sobre el producto. NO hace commit."""
        if delta == 0 and tipo != TipoMovimientoStock.INICIAL:
            return
        self.db.add(
            MovimientoStock(
                producto_id=producto.id,
                tipo=tipo.value,
                cantidad=delta,
                stock_resultante=producto.stock,
                venta_id=venta_id,
                nota=nota,
            )
        )

    def cambiar(self, producto_id: int, data: StockCambio) -> None:
        """Acción manual: llegada de mercadería o conteo físico. Confirma."""
        # Bloqueo de fila: si entra una venta a la vez, ningún cambio se pierde.
        producto = self.db.scalar(
            select(Producto)
            .where(Producto.id == producto_id, Producto.is_active.is_(True))
            .with_for_update()
        )
        if producto is None:
            raise ProductoNotFoundError()
        nota = (data.nota or "").strip() or None
        if data.accion == AccionStock.ENTRADA:
            self.aplicar(producto, data.cantidad, TipoMovimientoStock.ENTRADA, nota=nota)
        else:
            self.aplicar(
                producto, data.cantidad - producto.stock,
                TipoMovimientoStock.AJUSTE, nota=nota or "Conteo físico",
            )
        self.db.commit()

    def historial(self, producto_id: int, limite: int = 50) -> Sequence[MovimientoStock]:
        """Movimientos de un producto, los más recientes primero."""
        if self.db.get(Producto, producto_id) is None:
            raise ProductoNotFoundError()
        return self.db.scalars(
            select(MovimientoStock)
            .where(MovimientoStock.producto_id == producto_id)
            .order_by(MovimientoStock.fecha.desc(), MovimientoStock.id.desc())
            .limit(limite)
        ).all()
