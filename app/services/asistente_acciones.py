"""
Acciones del asistente: lo que puede HACER, siempre con permiso.

Cada acción tiene dos pasos:
- `preparar`: valida los datos y arma la tarjeta que ve el usuario. No cambia nada.
- `ejecutar`: se llama SOLO cuando el usuario confirma la tarjeta, y usa los
  mismos servicios que las pantallas del sistema.

La IA recibe de la tarjeta únicamente el título, el total y el aviso: no pongas
ahí datos privados de un cliente (la deuda va en `datos`).
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Callable, Literal, Optional

from pydantic import Field, WithJsonSchema, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import (
    AppException,
    CajaYaAbiertaError,
    ClienteNotFoundError,
    VentaNotFoundError,
    VentaYaAnuladaError,
)
from app.models.categoria import Categoria
from app.models.producto import Producto
from app.models.proveedor import Proveedor
from app.models.venta import Venta
from app.repositories.cliente_repository import ClienteRepository
from app.repositories.venta_repository import VentaRepository
from app.schemas.caja import CajaAbrir, CajaCerrar, MovimientoCajaCreate, TipoMovimientoCaja
from app.schemas.cliente import ClienteCreate
from app.schemas.credito import AbonoCreate
from app.schemas.gasto import CategoriaGasto, GastoCreate
from app.schemas.producto import ProductoCreate, ProductoUpdate
from app.schemas.stock import AccionStock, StockCambio
from app.schemas.venta import DescuentoTipo, MetodoPago, TipoPago, VentaCreate, VentaItemCreate
from app.services.asistente_consultas import Entrada, nombre_producto
from app.services.caja_service import CajaService
from app.services.cliente_service import ClienteService
from app.services.credito_service import CreditoService
from app.services.gasto_service import GastoService
from app.services.producto_service import ProductoService
from app.services.stock_service import StockService
from app.services.venta_service import VentaService
from app.utils.fechas import a_lima


class AccionInvalida(AppException):
    """Los datos no permiten preparar la acción; el mensaje lo lee la IA."""

    status_code = 400


# Para la IA el dinero es un número normal; aquí se maneja como Decimal exacto.
Soles = Annotated[
    Decimal, Field(gt=0, max_digits=12, decimal_places=2), WithJsonSchema({"type": "number"})
]
SolesOCero = Annotated[
    Decimal, Field(ge=0, max_digits=12, decimal_places=2), WithJsonSchema({"type": "number"})
]


def soles(monto: Any) -> str:
    return f"S/ {Decimal(monto):.2f}"


def tarjeta(
    titulo: str,
    boton: str,
    *,
    lineas: Optional[list[dict]] = None,
    datos: Optional[list[tuple[str, str]]] = None,
    total: Optional[str] = None,
    aviso: Optional[str] = None,
    peligro: bool = False,
) -> dict[str, Any]:
    return {
        "titulo": titulo,
        "boton": boton,
        "lineas": lineas or [],
        "datos": [{"etiqueta": e, "valor": v} for e, v in datos or []],
        "total": total,
        "aviso": aviso,
        "peligro": peligro,
    }


def resultado(texto: str, enlace: Optional[tuple[str, str]] = None, ia: str = "") -> dict:
    """`ia`: datos extra para que el asistente pueda seguir (por ejemplo, un id)."""
    return {
        "texto": texto,
        "enlace": {"texto": enlace[0], "ruta": enlace[1]} if enlace else None,
        "ia": ia,
    }


# ---------------------------------------------------------------------------
# Venta
# ---------------------------------------------------------------------------
class LineaVenta(Entrada):
    producto_id: Optional[int] = Field(default=None, description="Id del producto registrado")
    cantidad: int = Field(gt=0, le=100_000)
    descripcion: Optional[str] = Field(
        default=None, max_length=150, description="Solo si NO es un producto registrado"
    )
    precio: Optional[Soles] = Field(
        default=None, description="Precio unitario, solo para lo que no está registrado"
    )


class PrepararVenta(Entrada):
    items: list[LineaVenta] = Field(min_length=1, max_length=50)
    metodo_pago: MetodoPago = MetodoPago.EFECTIVO
    fiado: bool = Field(default=False, description="True si queda debiendo; exige cliente_id")
    cliente_id: Optional[int] = None
    descuento: SolesOCero = Decimal("0")
    descuento_es_porcentaje: bool = False
    fecha: Optional[date] = Field(
        default=None, description="Solo si la venta fue otro día (hasta 4 días atrás)"
    )


def _venta(d: PrepararVenta) -> VentaCreate:
    # Se juntan las líneas repetidas para validar el stock de una sola vez.
    cantidades: dict[int, int] = {}
    libres = []
    for i in d.items:
        if i.producto_id is not None:
            if i.precio is not None:
                raise AccionInvalida(
                    "El precio de un producto registrado no se cambia en la venta: "
                    "para rebajar usa descuento"
                )
            cantidades[i.producto_id] = cantidades.get(i.producto_id, 0) + i.cantidad
        elif not (i.descripcion or "").strip() or i.precio is None:
            raise AccionInvalida("Cada línea necesita producto_id, o descripcion y precio")
        else:
            libres.append(
                VentaItemCreate(cantidad=i.cantidad, descripcion=i.descripcion, precio=i.precio)
            )
    return VentaCreate(
        items=[VentaItemCreate(producto_id=p, cantidad=n) for p, n in cantidades.items()] + libres,
        metodo_pago=d.metodo_pago,
        tipo_pago=TipoPago.CREDITO if d.fiado else TipoPago.CONTADO,
        cliente_id=d.cliente_id,
        descuento=d.descuento,
        descuento_tipo=(
            (DescuentoTipo.PORCENTAJE if d.descuento_es_porcentaje else DescuentoTipo.MONTO)
            if d.descuento else None
        ),
        fecha=d.fecha,
    )


def preparar_venta(db: Session, d: PrepararVenta) -> dict:
    venta = _venta(d)
    if d.fiado and d.cliente_id is None:
        raise AccionInvalida("Para fiar falta el cliente: búscalo o prepara su registro")
    subtotal, descuento, total = VentaService(db).cotizar(venta)

    lineas, costo = [], Decimal("0")
    for item in venta.items:
        if item.producto_id is None:
            texto, precio = item.descripcion, Decimal(item.precio)
        else:
            p = ProductoService(db).get(item.producto_id)
            texto, precio = nombre_producto(p), Decimal(p.precio_venta)
            costo += Decimal(p.precio_compra) * item.cantidad
        lineas.append({
            "texto": texto,
            "detalle": f"{item.cantidad} × {soles(precio)}",
            "monto": soles(precio * item.cantidad),
        })

    datos = []
    if descuento:
        datos += [("Subtotal", soles(subtotal)), ("Descuento", f"− {soles(descuento)}")]
    datos.append(("Pago", "Fiado" if d.fiado else d.metodo_pago.value.capitalize()))
    if d.cliente_id is not None:
        cliente = ClienteRepository(db).get_by_id(d.cliente_id)
        if cliente is None or not cliente.is_active:
            raise ClienteNotFoundError()
        datos.append(("Cliente", cliente.nombre))
    if d.fecha:
        datos.append(("Fecha", f"{d.fecha:%d/%m/%Y}"))
    return tarjeta(
        "Registrar venta", "Confirmar venta", lineas=lineas, datos=datos, total=soles(total),
        aviso="Con este descuento vendes por debajo de lo que te costó."
        if descuento and total < costo else None,
    )


def ejecutar_venta(db: Session, d: PrepararVenta) -> dict:
    v = VentaService(db).registrar_venta(_venta(d))
    return resultado(
        f"Venta registrada: boleta {v.numero_boleta} por {soles(v.total)}",
        ("Ver boleta", f"/historial/{v.id}/boleta"),
    )


# ---------------------------------------------------------------------------
# Anular venta
# ---------------------------------------------------------------------------
class PrepararAnulacion(Entrada):
    boleta: str = Field(max_length=20, description="Número completo, por ejemplo B001-000012")
    motivo: str = Field(min_length=1, max_length=255)


def _venta_por_boleta(db: Session, boleta: str) -> Venta:
    venta_id = db.scalar(select(Venta.id).where(Venta.numero_boleta == boleta.strip().upper()))
    venta = VentaRepository(db).get_by_id(venta_id) if venta_id else None
    if venta is None:
        raise VentaNotFoundError(f"No existe la boleta {boleta}")
    return venta


def preparar_anulacion(db: Session, d: PrepararAnulacion) -> dict:
    v = _venta_por_boleta(db, d.boleta)
    if v.anulada:
        raise VentaYaAnuladaError()
    return tarjeta(
        f"Anular la boleta {v.numero_boleta}", "Sí, anular",
        lineas=[
            {
                "texto": nombre_producto(x.producto) if x.producto else x.descripcion_libre,
                "detalle": f"{x.cantidad} × {soles(x.precio)}",
                "monto": soles(x.subtotal),
            }
            for x in v.detalles
        ],
        datos=[("Fecha", f"{a_lima(v.fecha):%d/%m/%Y %H:%M}"), ("Motivo", d.motivo)],
        total=soles(v.total),
        aviso="Los productos vuelven al stock. Esto no se puede deshacer.",
        peligro=True,
    )


def ejecutar_anulacion(db: Session, d: PrepararAnulacion) -> dict:
    v = VentaService(db).anular_venta(_venta_por_boleta(db, d.boleta).id, d.motivo)
    return resultado(f"Boleta {v.numero_boleta} anulada", ("Ver historial", "/historial"))


# ---------------------------------------------------------------------------
# Gasto
# ---------------------------------------------------------------------------
class PrepararGasto(Entrada):
    monto: Soles
    descripcion: str = Field(min_length=1, max_length=255)
    categoria: CategoriaGasto = CategoriaGasto.OTRO
    metodo_pago: MetodoPago = MetodoPago.EFECTIVO


def preparar_gasto(db: Session, d: PrepararGasto) -> dict:
    return tarjeta(
        "Registrar gasto", "Confirmar gasto",
        datos=[
            ("Concepto", d.descripcion),
            ("Categoría", d.categoria.value.capitalize()),
            ("Pagado con", d.metodo_pago.value.capitalize()),
        ],
        total=soles(d.monto),
    )


def ejecutar_gasto(db: Session, d: PrepararGasto) -> dict:
    GastoService(db).registrar(
        GastoCreate(
            categoria=d.categoria, monto=d.monto,
            metodo_pago=d.metodo_pago.value, descripcion=d.descripcion,
        )
    )
    return resultado(f"Gasto registrado por {soles(d.monto)}", ("Ver gastos", "/gastos"))


# ---------------------------------------------------------------------------
# Stock y precios
# ---------------------------------------------------------------------------
class PrepararStock(Entrada):
    producto_id: int
    accion: AccionStock = Field(
        description="entrada = llegó mercadería y se suma; conteo = se contó y ese es el stock real"
    )
    cantidad: int = Field(ge=0, le=1_000_000)
    nota: Optional[str] = Field(default=None, max_length=255)


def preparar_stock(db: Session, d: PrepararStock) -> dict:
    p = ProductoService(db).get(d.producto_id)
    entrada = d.accion == AccionStock.ENTRADA
    if entrada and d.cantidad < 1:
        raise AccionInvalida("La cantidad que llegó debe ser al menos 1")
    nuevo = p.stock + d.cantidad if entrada else d.cantidad
    if nuevo == p.stock:
        raise AccionInvalida(f"El stock ya es {p.stock}: no hay nada que cambiar")
    datos = [("Stock ahora", str(p.stock)), ("Quedará en", str(nuevo))]
    if d.nota:
        datos.append(("Nota", d.nota))
    return tarjeta(
        "Agregar mercadería" if entrada else "Corregir stock",
        "Confirmar entrada" if entrada else "Corregir stock",
        lineas=[{
            "texto": nombre_producto(p), "detalle": p.codigo,
            "monto": f"{nuevo - p.stock:+d}",
        }],
        datos=datos,
    )


def ejecutar_stock(db: Session, d: PrepararStock) -> dict:
    StockService(db).cambiar(
        d.producto_id, StockCambio(accion=d.accion, cantidad=d.cantidad, nota=d.nota)
    )
    p = ProductoService(db).get(d.producto_id)
    return resultado(f"Stock actualizado: quedan {p.stock}", ("Ver productos", "/productos"))


class PrepararPrecio(Entrada):
    producto_id: int
    precio_venta: Optional[Soles] = None
    precio_compra: Optional[Soles] = None

    @model_validator(mode="after")
    def _alguno(self):
        if self.precio_venta is None and self.precio_compra is None:
            raise ValueError("Indica precio_venta o precio_compra")
        return self


def preparar_precio(db: Session, d: PrepararPrecio) -> dict:
    p = ProductoService(db).get(d.producto_id)
    datos = [("Producto", nombre_producto(p))]
    if d.precio_venta is not None:
        datos.append(("Precio de venta", f"{soles(p.precio_venta)} → {soles(d.precio_venta)}"))
    if d.precio_compra is not None:
        datos.append(("Precio de compra", f"{soles(p.precio_compra)} → {soles(d.precio_compra)}"))
    venta = d.precio_venta if d.precio_venta is not None else p.precio_venta
    compra = d.precio_compra if d.precio_compra is not None else p.precio_compra
    return tarjeta(
        "Cambiar precio", "Confirmar precio", datos=datos,
        aviso="El precio de venta queda por debajo del costo." if venta < compra else None,
    )


def ejecutar_precio(db: Session, d: PrepararPrecio) -> dict:
    p = ProductoService(db).update(
        d.producto_id,
        ProductoUpdate(**d.model_dump(exclude={"producto_id"}, exclude_none=True)),
    )
    return resultado(f"Precio actualizado: {p.nombre}", ("Ver productos", "/productos"))


# ---------------------------------------------------------------------------
# Altas
# ---------------------------------------------------------------------------
class PrepararProducto(Entrada):
    nombre: str = Field(min_length=1, max_length=150)
    marca: str = Field(min_length=1, max_length=100)
    modelo: Optional[str] = Field(default=None, max_length=100)
    color: Optional[str] = Field(default=None, max_length=100)
    categoria_id: int
    proveedor_id: int
    precio_compra: Soles
    precio_venta: Soles
    stock: int = Field(ge=0, le=1_000_000)
    stock_minimo: int = Field(default=3, ge=0, le=1_000_000)


def preparar_producto(db: Session, d: PrepararProducto) -> dict:
    categoria, proveedor = db.get(Categoria, d.categoria_id), db.get(Proveedor, d.proveedor_id)
    if categoria is None or proveedor is None:
        raise AccionInvalida("La categoría o el proveedor no existe: consulta la lista")
    igual = db.scalar(
        select(Producto.codigo).where(
            Producto.is_active.is_(True), Producto.nombre == d.nombre, Producto.marca == d.marca,
            Producto.modelo == d.modelo, Producto.color == d.color,
        ).limit(1)
    )
    aviso = None
    if igual:
        aviso = f"Ya existe uno igual con el código {igual}."
    elif d.precio_venta < d.precio_compra:
        aviso = "El precio de venta queda por debajo del costo."
    return tarjeta(
        "Crear producto", "Crear producto",
        datos=[
            ("Producto", nombre_producto(d)),
            ("Categoría", categoria.nombre), ("Proveedor", proveedor.nombre),
            ("Precio de compra", soles(d.precio_compra)),
            ("Precio de venta", soles(d.precio_venta)),
            ("Stock", f"{d.stock} (mínimo {d.stock_minimo})"),
        ],
        aviso=aviso,
    )


def ejecutar_producto(db: Session, d: PrepararProducto) -> dict:
    p = ProductoService(db).create(ProductoCreate(**d.model_dump()))
    return resultado(
        f"Producto creado con el código {p.codigo}", ("Ver productos", "/productos"),
        ia=f"producto_id={p.id}",
    )


class PrepararCliente(Entrada):
    nombre: str = Field(min_length=1, max_length=150)
    telefono: Optional[str] = Field(default=None, max_length=20)


def preparar_cliente(db: Session, d: PrepararCliente) -> dict:
    datos = [("Nombre", d.nombre)]
    if d.telefono:
        datos.append(("Teléfono", d.telefono))
    return tarjeta("Registrar cliente", "Registrar cliente", datos=datos)


def ejecutar_cliente(db: Session, d: PrepararCliente) -> dict:
    c = ClienteService(db).create(ClienteCreate(nombre=d.nombre, telefono=d.telefono))
    return resultado(
        f"Cliente registrado: {c.nombre}", ("Ver clientes", "/clientes"), ia=f"cliente_id={c.id}"
    )


# ---------------------------------------------------------------------------
# Pago de una deuda
# ---------------------------------------------------------------------------
class PrepararAbono(Entrada):
    cliente_id: int
    monto: Soles
    metodo_pago: MetodoPago = MetodoPago.EFECTIVO
    boleta: Optional[str] = Field(
        default=None, max_length=20, description="Si se omite, la deuda más antigua"
    )


def _deuda(db: Session, d: PrepararAbono) -> Venta:
    """Boleta a la que se aplica el pago. Sus mensajes no revelan montos a la IA."""
    pendientes = sorted(
        (
            v for v in VentaRepository(db).get_creditos_by_cliente(d.cliente_id)
            if v.saldo_pendiente > 0 and not v.anulada
        ),
        key=lambda v: (v.fecha, v.id),
    )
    if d.boleta:
        pendientes = [v for v in pendientes if v.numero_boleta == d.boleta.strip().upper()]
    if not pendientes:
        raise AccionInvalida("Ese cliente no tiene una deuda pendiente que coincida")
    if d.monto > pendientes[0].saldo_pendiente:
        raise AccionInvalida(
            f"El pago supera lo que debe en la boleta {pendientes[0].numero_boleta}. "
            "Pide al usuario revisar el saldo en la pantalla Clientes."
        )
    return pendientes[0]


def preparar_abono(db: Session, d: PrepararAbono) -> dict:
    cliente = ClienteRepository(db).get_by_id(d.cliente_id)
    if cliente is None:
        raise ClienteNotFoundError()
    v = _deuda(db, d)
    return tarjeta(
        "Registrar pago de deuda", "Confirmar pago",
        datos=[
            ("Cliente", cliente.nombre), ("Boleta", v.numero_boleta),
            ("Pagado con", d.metodo_pago.value.capitalize()),
            ("Debe ahora", soles(v.saldo_pendiente)),
            ("Quedará debiendo", soles(v.saldo_pendiente - d.monto)),
        ],
        total=soles(d.monto),
    )


def ejecutar_abono(db: Session, d: PrepararAbono) -> dict:
    v = _deuda(db, d)
    boleta = v.numero_boleta
    CreditoService(db).registrar_abono(
        v.id, AbonoCreate(monto=d.monto, metodo_pago=d.metodo_pago.value)
    )
    return resultado(
        f"Pago de {soles(d.monto)} registrado en la boleta {boleta}", ("Ver clientes", "/clientes")
    )


# ---------------------------------------------------------------------------
# Caja
# ---------------------------------------------------------------------------
class PrepararCaja(Entrada):
    accion: Literal["abrir", "cerrar", "ingreso", "egreso"]
    monto: SolesOCero = Field(
        description="abrir: fondo inicial. cerrar: efectivo contado. Resto: dinero que entra o sale"
    )
    motivo: Optional[str] = Field(default=None, max_length=255)


def preparar_caja(db: Session, d: PrepararCaja) -> dict:
    servicio = CajaService(db)
    motivo = [("Motivo", d.motivo)] if d.motivo else []
    if d.accion == "abrir":
        if servicio.repo.get_abierta() is not None:
            raise CajaYaAbiertaError()
        return tarjeta("Abrir caja", "Abrir caja", datos=motivo, total=soles(d.monto))

    caja = servicio.actual()  # lanza si no hay caja abierta
    if d.accion == "cerrar":
        diferencia = d.monto - caja.monto_esperado
        return tarjeta(
            "Cerrar caja", "Cerrar caja",
            datos=[("Debería haber", soles(caja.monto_esperado)), *motivo],
            total=soles(d.monto),
            aviso=None if not diferencia else
            f"{'Sobran' if diferencia > 0 else 'Faltan'} {soles(abs(diferencia))}.",
        )
    if d.monto <= 0:
        raise AccionInvalida("El monto debe ser mayor que cero")
    return tarjeta(
        "Ingreso a caja" if d.accion == "ingreso" else "Retiro de caja", "Confirmar",
        datos=motivo, total=soles(d.monto),
    )


def ejecutar_caja(db: Session, d: PrepararCaja) -> dict:
    servicio = CajaService(db)
    if d.accion == "abrir":
        servicio.abrir(CajaAbrir(monto_inicial=d.monto, nota=d.motivo))
        texto = f"Caja abierta con {soles(d.monto)}"
    elif d.accion == "cerrar":
        servicio.cerrar(CajaCerrar(monto_declarado=d.monto, nota=d.motivo))
        texto = "Caja cerrada"
    else:
        servicio.registrar_movimiento(
            MovimientoCajaCreate(
                tipo=TipoMovimientoCaja(d.accion), monto=d.monto, motivo=d.motivo
            )
        )
        texto = f"{'Ingreso' if d.accion == 'ingreso' else 'Retiro'} de {soles(d.monto)} registrado"
    return resultado(texto, ("Ver caja", "/caja"))


@dataclass(frozen=True)
class Accion:
    entrada: type[Entrada]
    preparar: Callable[[Session, Any], dict]
    ejecutar: Callable[[Session, Any], dict]
    etiqueta: str
    descripcion: str


ACCIONES: dict[str, Accion] = {
    "preparar_venta": Accion(
        PrepararVenta, preparar_venta, ejecutar_venta, "Preparando la venta",
        "Prepara una venta. El precio de los productos registrados lo pone el sistema. "
        "Para rebajar usa descuento, que se aplica al total.",
    ),
    "preparar_anulacion": Accion(
        PrepararAnulacion, preparar_anulacion, ejecutar_anulacion, "Preparando la anulación",
        "Prepara la anulación completa de una boleta (devolución).",
    ),
    "preparar_gasto": Accion(
        PrepararGasto, preparar_gasto, ejecutar_gasto, "Preparando el gasto",
        "Prepara el registro de un gasto del negocio. Pagar a un proveedor es categoría pedido.",
    ),
    "preparar_stock": Accion(
        PrepararStock, preparar_stock, ejecutar_stock, "Preparando el cambio de stock",
        "Prepara la entrada de mercadería o la corrección de stock de UN producto. "
        "Para varios, llámala una vez por cada uno.",
    ),
    "preparar_precio": Accion(
        PrepararPrecio, preparar_precio, ejecutar_precio, "Preparando el precio",
        "Prepara el cambio de precio de venta o de compra de un producto.",
    ),
    "preparar_producto": Accion(
        PrepararProducto, preparar_producto, ejecutar_producto, "Preparando el producto",
        "Prepara la creación de un producto. Busca antes si ya existe, y pide al usuario "
        "los precios o datos que falten en vez de inventarlos.",
    ),
    "preparar_cliente": Accion(
        PrepararCliente, preparar_cliente, ejecutar_cliente, "Preparando el cliente",
        "Prepara el registro de un cliente nuevo. Busca antes si ya existe.",
    ),
    "preparar_abono": Accion(
        PrepararAbono, preparar_abono, ejecutar_abono, "Preparando el pago",
        "Prepara el registro de un pago que hace un cliente sobre lo que debe.",
    ),
    "preparar_caja": Accion(
        PrepararCaja, preparar_caja, ejecutar_caja, "Preparando la caja",
        "Prepara abrir o cerrar la caja del día, o un ingreso o retiro de efectivo.",
    ),
}
