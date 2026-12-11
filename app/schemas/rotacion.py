"""Schemas del reporte de rotación y de las sugerencias de compra."""

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Optional

from pydantic import BaseModel


class Rotacion(str, Enum):
    RAPIDA = "rapida"          # el 20 % que más rápido se vende
    NORMAL = "normal"
    LENTA = "lenta"            # el 30 % más lento de los que sí se venden
    SIN_VENTAS = "sin_ventas"  # ninguna venta en el periodo
    NUEVO = "nuevo"            # sin ventas, pero recién agregado


class Tendencia(str, Enum):
    SUBE = "sube"
    BAJA = "baja"
    ESTABLE = "estable"
    NUEVA = "nueva"  # no hay periodo anterior con qué comparar


class FiltroRotacion(str, Enum):
    RAPIDA = "rapida"
    NORMAL = "normal"
    LENTA = "lenta"
    SIN_VENTAS = "sin_ventas"
    POR_AGOTARSE = "por_agotarse"


class Agrupar(str, Enum):
    PRODUCTO = "producto"
    MODELO = "modelo"


class OrdenRotacion(str, Enum):
    VELOCIDAD = "velocidad"
    UNIDADES = "unidades"
    DIAS_STOCK = "dias_stock"
    MONTO = "monto"


class RotacionItem(BaseModel):
    """Un producto, o un modelo con todos sus colores."""

    clave: str
    producto_id: Optional[int] = None  # None si agrupa varios productos
    codigo: Optional[str] = None
    nombre: str
    marca: str
    modelo: Optional[str] = None
    color: Optional[str] = None
    stock: int
    unidades: int
    veces_vendido: int  # boletas distintas
    monto: Decimal
    venta_diaria: float
    # Días del periodo en que hubo stock para vender.
    dias_disponibles: float
    # Días que alcanza el stock al ritmo actual; None si no se vende.
    dias_stock: Optional[float] = None
    tendencia: Tendencia
    variacion_pct: Optional[int] = None
    rotacion: Rotacion
    por_agotarse: bool
    # Menos de 3 boletas: el ritmo es solo referencial.
    pocos_datos: bool
    valor_stock: Decimal
    variantes: list["RotacionItem"] = []


class RotacionResumen(BaseModel):
    """Conteos para las tarjetas (sobre todo el inventario activo)."""

    rapida: int
    por_agotarse: int
    sin_ventas: int
    dinero_sin_movimiento: Decimal


class LineaLibreFrecuente(BaseModel):
    """Producto escrito a mano varias veces: conviene registrarlo."""

    descripcion: str
    veces: int
    unidades: int
    monto: Decimal


class ReporteRotacion(BaseModel):
    desde: date
    hasta: date
    resumen: RotacionResumen
    total: int
    page: int
    page_size: int
    items: list[RotacionItem]
    lineas_libres: list[LineaLibreFrecuente]


class Urgencia(str, Enum):
    HOY = "hoy"          # agotado, o se acaba antes de que llegue el pedido
    SEMANA = "semana"    # se acabaría en los 7 días siguientes
    ESPERAR = "esperar"  # bajo el mínimo, pero alcanza o no se vende


class SugerenciaCompra(BaseModel):
    producto_id: int
    codigo: str
    nombre: str
    marca: str
    modelo: Optional[str] = None
    color: Optional[str] = None
    proveedor_id: int
    proveedor: str
    proveedor_telefono: Optional[str] = None
    dias_entrega: int
    stock: int
    stock_minimo: int
    venta_diaria: float
    dias_stock: Optional[float] = None
    pocos_datos: bool
    urgencia: Urgencia
    cantidad_sugerida: int
    costo_unitario: Decimal
