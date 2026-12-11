"""
Consultas del asistente: lo que puede LEER del sistema.

Cada consulta es un modelo Pydantic (los datos que pide) y una función que
devuelve un resumen compacto. A la IA nunca se le envían documentos, teléfonos
ni deudas de clientes; solo el nombre, cuando hace falta elegir a uno.
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import CajaNoAbiertaError
from app.models.categoria import Categoria
from app.models.cliente import Cliente
from app.models.gasto import Gasto
from app.models.producto import Producto
from app.models.proveedor import Proveedor
from app.models.venta import DetalleVenta, Venta
from app.schemas.rotacion import FiltroRotacion, OrdenRotacion
from app.services.caja_service import CajaService
from app.services.combos_service import CombosService
from app.services.gasto_service import GastoService
from app.services.rentabilidad_service import RentabilidadService
from app.services.rotacion_service import RotacionService
from app.services.venta_service import VentaService
from app.utils.fechas import a_lima, filtro_dias

_MAX = 15


class Entrada(BaseModel):
    """Base de los datos que envía la IA: rechaza campos inventados."""

    model_config = ConfigDict(extra="forbid")


class Rango(Entrada):
    desde: date = Field(description="Primer día, AAAA-MM-DD")
    hasta: date = Field(description="Último día incluido, AAAA-MM-DD")

    @model_validator(mode="after")
    def _ordenado(self):
        if self.desde > self.hasta:
            raise ValueError("'desde' no puede ser posterior a 'hasta'")
        if (self.hasta - self.desde).days > 366:
            raise ValueError("El rango máximo es de un año")
        return self


def nombre_producto(p: Any) -> str:
    """Nombre con marca, modelo y color: varios productos comparten nombre."""
    detalle = " · ".join(x for x in (p.marca, p.modelo, p.color) if x)
    return f"{p.nombre} ({detalle})" if detalle else p.nombre


def _coincide(texto: str, *columnas):
    """Cada palabra debe aparecer en alguna de las columnas."""
    condiciones = []
    for palabra in texto.split()[:8]:
        patron = palabra.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        condiciones.append(
            or_(*(c.ilike(f"%{patron}%", escape="\\") for c in columnas))
        )
    return condiciones


# ---------------------------------------------------------------------------
# Productos
# ---------------------------------------------------------------------------
class BuscarProductos(Entrada):
    texto: str = Field(
        default="", max_length=120,
        description="Palabras del nombre, marca, modelo, color, código o categoría. "
        "Todas deben coincidir: usa pocas y en singular.",
    )
    estado: Optional[Literal["agotado", "bajo_stock", "disponible"]] = None


def buscar_productos(db: Session, d: BuscarProductos) -> dict:
    filtros = [Producto.is_active.is_(True)] + _coincide(
        d.texto, Producto.nombre, Producto.marca, Producto.modelo,
        Producto.color, Producto.codigo, Categoria.nombre,
    )
    if d.estado:
        filtros.append(Producto.estado == d.estado)
    base = select(Producto).join(Producto.categoria).where(*filtros)
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    productos = db.scalars(
        base.options(joinedload(Producto.categoria))
        .order_by(Producto.nombre, Producto.id).limit(_MAX)
    ).all()
    return {
        "total": total,
        "mostrados": len(productos),
        "productos": [
            {
                "producto_id": p.id, "codigo": p.codigo, "nombre": p.nombre,
                "marca": p.marca, "modelo": p.modelo, "color": p.color,
                "categoria": p.categoria.nombre, "precio_venta": p.precio_venta,
                "precio_compra": p.precio_compra, "stock": p.stock,
                "stock_minimo": p.stock_minimo, "estado": p.estado,
            }
            for p in productos
        ],
    }


class SinDatos(Entrada):
    pass


def categorias_y_proveedores(db: Session, _: SinDatos) -> dict:
    return {
        "categorias": [
            {"categoria_id": i, "nombre": n}
            for i, n in db.execute(
                select(Categoria.id, Categoria.nombre).order_by(Categoria.nombre)
            )
        ],
        "proveedores": [
            {"proveedor_id": i, "nombre": n}
            for i, n in db.execute(
                select(Proveedor.id, Proveedor.nombre).order_by(Proveedor.nombre)
            )
        ],
    }


# ---------------------------------------------------------------------------
# Ventas y reportes
# ---------------------------------------------------------------------------
def resumen_ventas(db: Session, d: Rango) -> dict:
    filtros = [Venta.anulada.is_(False), *filtro_dias(Venta.fecha, d.desde, d.hasta)]
    ventas = db.execute(
        select(Venta.fecha, Venta.total, Venta.metodo_pago, Venta.tipo_pago).where(*filtros)
    ).all()
    total = sum((Decimal(v.total) for v in ventas), Decimal("0.00"))

    por_dia = (d.hasta - d.desde).days <= 31
    serie: dict[str, list] = {}
    pagos: dict[str, Decimal] = {}
    for v in ventas:
        dia = a_lima(v.fecha).date()
        fila = serie.setdefault(str(dia) if por_dia else f"{dia:%Y-%m}", [0, Decimal("0.00")])
        fila[0] += 1
        fila[1] += v.total
        forma = "fiado" if v.tipo_pago == "credito" else v.metodo_pago
        pagos[forma] = pagos.get(forma, Decimal("0.00")) + v.total
    return {
        "total_vendido": total,
        "ventas": len(ventas),
        "promedio_por_venta": round(total / len(ventas), 2) if ventas else 0,
        "por_forma_de_pago": pagos,
        "por_dia" if por_dia else "por_mes": [
            {"periodo": k, "ventas": n, "monto": m} for k, (n, m) in sorted(serie.items())
        ],
        "nota": "Con descuentos aplicados y sin ventas anuladas. "
        "Un periodo que no aparece no tuvo ventas.",
    }


class ProductosVendidos(Rango):
    texto: str = Field(default="", max_length=120, description="Filtrar por nombre, marca o modelo")
    filtro: Optional[FiltroRotacion] = Field(
        default=None, description="sin_ventas = parados; por_agotarse = se acaban pronto"
    )
    orden: OrdenRotacion = OrdenRotacion.UNIDADES


def productos_vendidos(db: Session, d: ProductosVendidos) -> dict:
    r = RotacionService(db).reporte(
        desde=d.desde, hasta=d.hasta, filtro=d.filtro, orden=d.orden,
        q=d.texto, page_size=_MAX,
    )
    return {
        "total": r.total,
        "resumen": r.resumen.model_dump(),
        "productos": [
            {
                "producto_id": i.producto_id, "producto": nombre_producto(i),
                "stock": i.stock, "unidades": i.unidades, "boletas": i.veces_vendido,
                "monto": i.monto, "venta_por_dia": round(i.venta_diaria, 2),
                "dias_que_alcanza_el_stock": i.dias_stock,
                "tendencia": i.tendencia.value, "rotacion": i.rotacion.value,
                "pocos_datos": i.pocos_datos,
            }
            for i in r.items
        ],
    }


class QuePedir(Entrada):
    cobertura: int = Field(default=30, ge=7, le=120, description="Días de venta que debe cubrir")


def que_pedir(db: Session, d: QuePedir) -> dict:
    sugerencias = RotacionService(db).sugerencias(cobertura=d.cobertura)
    return {
        "total": len(sugerencias),
        "costo_total": sum(
            (s.costo_unitario * s.cantidad_sugerida for s in sugerencias), Decimal("0.00")
        ),
        "productos": [
            {
                "producto_id": s.producto_id, "producto": nombre_producto(s),
                "proveedor": s.proveedor, "stock": s.stock,
                "urgencia": s.urgencia.value, "pedir": s.cantidad_sugerida,
                "costo": s.costo_unitario * s.cantidad_sugerida,
                "pocos_datos": s.pocos_datos,
            }
            for s in sugerencias[:25]
        ],
    }


class Combos(Entrada):
    descuento: int = Field(default=20, ge=5, le=50, description="Rebaja % en el que no sale")


def combos(db: Session, d: Combos) -> dict:
    s = CombosService(db).sugerir(d.descuento)

    def fila(c) -> dict:
        return {
            "sale": nombre_producto(c.gancho), "sale_id": c.gancho.producto_id,
            "no_sale": nombre_producto(c.acompanante), "no_sale_id": c.acompanante.producto_id,
            "precio_normal": c.precio_normal, "precio_combo": c.precio_combo,
            "descuento_soles": c.ahorro, "ganancia": c.ganancia,
            "se_pueden_armar": c.cantidad_posible, "motivo": c.motivo.value,
        }

    return {
        "para_mover_lo_parado": [fila(c) for c in s.mover[:8]],
        "ya_se_compran_juntos": [fila(c) for c in s.juntos[:8]],
    }


def ganancias(db: Session, d: Rango) -> dict:
    r = RentabilidadService(db).reporte(d.desde, d.hasta, agrupar="mes")
    # El reporte suma líneas: los descuentos de la boleta se restan aquí.
    descuentos = Decimal(
        db.scalar(
            select(func.coalesce(func.sum(Venta.descuento), 0)).where(
                Venta.anulada.is_(False), *filtro_dias(Venta.fecha, d.desde, d.hasta)
            )
        )
    ).quantize(Decimal("0.01"))
    return {
        "vendido": r.resumen.ingresos - descuentos,
        "costo_de_lo_vendido": r.resumen.costo,
        "descuentos": descuentos,
        "ganancia": r.resumen.ganancia - descuentos,
        "productos_que_mas_ganan": [
            {
                "producto": nombre_producto(p), "unidades": p.unidades_vendidas,
                "ganancia": p.ganancia, "margen_pct": p.margen_pct,
            }
            for p in sorted(r.por_producto, key=lambda p: p.ganancia, reverse=True)[:10]
        ],
        "nota": "La ganancia NO resta gastos como luz o alquiler. "
        "La de cada producto es antes de descuentos.",
    }


class VerVentas(Entrada):
    boleta: Optional[str] = Field(default=None, max_length=20, description="Número o parte de él")
    desde: Optional[date] = None
    hasta: Optional[date] = None


def ver_ventas(db: Session, d: VerVentas) -> dict:
    ventas, total, *_ = VentaService(db).listar_historial(
        page=1, page_size=_MAX, boleta=d.boleta, fecha_inicio=d.desde, fecha_fin=d.hasta
    )
    return {
        "total": total,
        "ventas": [
            {
                "boleta": v.numero_boleta, "fecha": f"{a_lima(v.fecha):%Y-%m-%d %H:%M}",
                "total": v.total, "descuento": v.descuento, "metodo_pago": v.metodo_pago,
                "fiado": v.tipo_pago == "credito", "anulada": v.anulada,
                "productos": [
                    {
                        "producto": nombre_producto(x.producto) if x.producto
                        else x.descripcion_libre,
                        "cantidad": x.cantidad, "precio": x.precio,
                    }
                    for x in v.detalles
                ],
            }
            for v in ventas
        ],
    }


# ---------------------------------------------------------------------------
# Dinero y clientes
# ---------------------------------------------------------------------------
def dinero(db: Session, d: Rango) -> dict:
    saldo = GastoService(db).saldo()
    try:
        c = CajaService(db).actual()
        caja: dict = {
            "abierta": True, "monto_inicial": c.monto_inicial,
            "ventas_en_efectivo": c.ventas_efectivo, "deberia_haber": c.monto_esperado,
        }
    except CajaNoAbiertaError:
        caja = {"abierta": False}
    gastos = db.execute(
        select(Gasto.categoria, func.count(), func.sum(Gasto.monto))
        .where(*filtro_dias(Gasto.fecha, d.desde, d.hasta))
        .group_by(Gasto.categoria)
    ).all()
    return {
        "saldo_actual": {
            "efectivo": saldo.efectivo.saldo, "yape": saldo.yape.saldo, "total": saldo.total,
        },
        "caja": caja,
        "gastos_del_periodo": [
            {"categoria": k, "cantidad": n, "monto": m} for k, n, m in gastos
        ],
        "total_gastos": sum((Decimal(m) for _, _, m in gastos), Decimal("0.00")),
    }


class BuscarClientes(Entrada):
    nombre: str = Field(min_length=2, max_length=100)


def buscar_clientes(db: Session, d: BuscarClientes) -> dict:
    filas = db.execute(
        select(Cliente.id, Cliente.nombre)
        .where(Cliente.is_active.is_(True), *_coincide(d.nombre, Cliente.nombre))
        .order_by(Cliente.nombre).limit(10)
    ).all()
    return {"clientes": [{"cliente_id": i, "nombre": n} for i, n in filas]}


# nombre: (datos que pide, función, qué ve el usuario mientras tanto, descripción)
CONSULTAS: dict[str, tuple] = {
    "buscar_productos": (
        BuscarProductos, buscar_productos, "Buscando productos",
        "Busca productos del inventario con precio, costo y stock. Úsala siempre para "
        "obtener el producto_id antes de preparar una venta, stock o precio. Devuelve "
        f"hasta {_MAX}; 'total' indica cuántos hay.",
    ),
    "categorias_y_proveedores": (
        SinDatos, categorias_y_proveedores, "Revisando categorías y proveedores",
        "Lista categorías y proveedores con su id. Necesaria para crear un producto.",
    ),
    "resumen_ventas": (
        Rango, resumen_ventas, "Revisando tus ventas",
        "Total vendido, número de ventas, formas de pago y detalle por día (o por mes si "
        "el rango pasa de 31 días). Para comparar periodos, llámala una vez por periodo.",
    ),
    "productos_vendidos": (
        ProductosVendidos, productos_vendidos, "Analizando qué se vende más",
        "Qué productos se venden más o menos en un periodo, su ritmo, tendencia y cuántos "
        "días alcanza el stock. Con filtro=sin_ventas muestra lo que no se mueve.",
    ),
    "que_pedir": (
        QuePedir, que_pedir, "Calculando qué pedir",
        "Qué comprar a los proveedores, cuánto y a qué costo, según el ritmo de venta. "
        "pedir=0: está bajo el mínimo pero casi no se vende; no conviene comprarlo.",
    ),
    "combos": (
        Combos, combos, "Armando combos",
        "Combos sugeridos: un producto que sale con uno que no sale, sin vender bajo el costo.",
    ),
    "ganancias": (
        Rango, ganancias, "Calculando ganancias",
        "Cuánto se ganó en un periodo y qué productos dejan más ganancia.",
    ),
    "ver_ventas": (
        VerVentas, ver_ventas, "Buscando boletas",
        "Boletas registradas con sus productos, las más recientes primero.",
    ),
    "dinero": (
        Rango, dinero, "Revisando caja y saldo",
        "Saldo en efectivo y Yape, estado de la caja y gastos del periodo.",
    ),
    "buscar_clientes": (
        BuscarClientes, buscar_clientes, "Buscando al cliente",
        "Busca clientes por nombre y devuelve su cliente_id. No incluye teléfonos, "
        "documentos ni deudas.",
    ),
}
