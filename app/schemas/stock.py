"""Schemas del historial de stock (entradas, conteos y movimientos)."""

from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.utils.fechas import FechaPeru


class TipoMovimientoStock(str, Enum):
    """Motivo de un cambio de stock."""

    INICIAL = "inicial"      # stock con el que empezó el registro
    ENTRADA = "entrada"      # llegó mercadería
    AJUSTE = "ajuste"        # corrección manual / conteo
    VENTA = "venta"
    EDICION = "edicion"      # se modificó una venta
    ANULACION = "anulacion"  # se anuló una venta


class AccionStock(str, Enum):
    """Acciones manuales permitidas."""

    ENTRADA = "entrada"  # suma `cantidad` al stock
    CONTEO = "conteo"    # fija el stock en `cantidad`


class StockCambio(BaseModel):
    """Registra la llegada de mercadería o corrige el stock tras un conteo."""

    accion: AccionStock
    cantidad: int = Field(..., ge=0, le=1_000_000)
    nota: Optional[str] = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _entrada_positiva(self) -> "StockCambio":
        if self.accion == AccionStock.ENTRADA and self.cantidad < 1:
            raise ValueError("La cantidad que llegó debe ser al menos 1")
        return self


class MovimientoStockResponse(BaseModel):
    """Un movimiento del historial."""

    id: int
    tipo: TipoMovimientoStock
    cantidad: int
    stock_resultante: int
    venta_id: Optional[int]
    nota: Optional[str]
    fecha: FechaPeru

    model_config = ConfigDict(from_attributes=True)
