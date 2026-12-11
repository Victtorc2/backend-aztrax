"""Schemas de las sugerencias de combos."""

from decimal import Decimal
from enum import Enum
from typing import Optional

from pydantic import BaseModel


class MotivoCombo(str, Enum):
    JUNTOS = "juntos"          # ya se vendieron en la misma boleta
    CATEGORIAS = "categorias"  # sus categorías suelen comprarse juntas
    GANCHO = "gancho"          # sin compras juntas: lo respalda solo el gancho


class ComboProducto(BaseModel):
    producto_id: int
    codigo: str
    nombre: str
    marca: str
    modelo: Optional[str] = None
    color: Optional[str] = None
    categoria: str
    precio: Decimal
    stock: int
    venta_diaria: float
    valor_stock: Decimal  # al costo


class Combo(BaseModel):
    gancho: ComboProducto
    acompanante: ComboProducto
    motivo: MotivoCombo
    boletas: int             # boletas que respaldan el motivo
    precio_normal: Decimal
    precio_combo: Decimal
    ahorro: Decimal
    ganancia: Decimal
    ganancia_extra: Decimal  # frente a vender solo el gancho
    cantidad_posible: int    # combos que se pueden armar sin agotar el gancho


class SugerenciasCombos(BaseModel):
    mover: list[Combo]
    juntos: list[Combo]
    # Productos parados sin precio de compra o sin margen para rebajar.
    omitidos: int
