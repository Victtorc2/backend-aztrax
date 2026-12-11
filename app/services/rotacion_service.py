"""
Servicio de rotación: qué tan rápido se vende cada producto.

La medida central es la VENTA DIARIA de un periodo:

    venta diaria = unidades vendidas / días en que hubo stock para vender

Detalles que la hacen fiable:
- Los productos nuevos se miden desde que se crearon.
- Se descuentan los días agotados (según `movimientos_stock`): un producto que
  se acabó en una semana se vende más rápido que otro con las mismas ventas en
  un mes entero.
- Nunca se divide entre menos de MIN_DIAS, para que una venta suelta en un
  producto recién llegado no lo ponga primero.

De ahí salen los días que alcanza el stock, la tendencia frente al periodo
anterior y la cantidad sugerida de compra.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import ceil
from typing import Iterable, Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import RangoFechasInvalidoError
from app.models.movimiento_stock import MovimientoStock
from app.models.producto import Producto
from app.models.venta import DetalleVenta, Venta
from app.schemas.rotacion import (
    Agrupar,
    FiltroRotacion,
    LineaLibreFrecuente,
    OrdenRotacion,
    ReporteRotacion,
    Rotacion,
    RotacionItem,
    RotacionResumen,
    SugerenciaCompra,
    Tendencia,
    Urgencia,
)
from app.utils.fechas import (
    a_lima,
    a_utc,
    ahora_utc,
    filtro_dias,
    fin_dia_utc,
    inicio_dia_utc,
)

_CERO = Decimal("0.00")
_UN_DIA = 86400


@dataclass
class _Ventas:
    """Ventas de un producto en un periodo."""

    unidades: int = 0
    monto: Decimal = _CERO
    boletas: set = field(default_factory=set)


class RotacionService:
    """Calcula rotación y sugerencias de compra."""

    MAX_DIAS = 366
    MIN_DIAS = 7
    # Variación mínima (%) para decir que las ventas suben o bajan.
    UMBRAL_TENDENCIA = 20
    # Ventana de respaldo cuando un producto estuvo agotado casi todo el periodo.
    DIAS_RESPALDO = 180

    def __init__(self, db: Session) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Datos base
    # ------------------------------------------------------------------
    def _productos(self) -> Sequence[Producto]:
        return self.db.scalars(
            select(Producto)
            .where(Producto.is_active.is_(True))
            .options(joinedload(Producto.proveedor))
        ).all()

    def _ventas(self, inicio: datetime, fin: datetime) -> dict[int, _Ventas]:
        """Ventas no anuladas por producto en [inicio, fin)."""
        filas = self.db.execute(
            select(
                DetalleVenta.producto_id,
                DetalleVenta.venta_id,
                func.sum(DetalleVenta.cantidad),
                func.sum(DetalleVenta.subtotal),
            )
            .join(Venta, Venta.id == DetalleVenta.venta_id)
            .where(
                Venta.anulada.is_(False),
                Venta.fecha >= inicio,
                Venta.fecha < fin,
                DetalleVenta.producto_id.is_not(None),
            )
            .group_by(DetalleVenta.producto_id, DetalleVenta.venta_id)
        ).all()
        ventas: dict[int, _Ventas] = defaultdict(_Ventas)
        for producto_id, venta_id, unidades, monto in filas:
            v = ventas[producto_id]
            v.unidades += int(unidades)
            v.monto += Decimal(monto)
            v.boletas.add(venta_id)
        return ventas

    def _movimientos(self) -> dict[int, list[tuple[datetime, int]]]:
        """
        (fecha, stock resultante) por producto, en orden cronológico.

        Solo de productos que alguna vez llegaron a cero: los demás nunca
        estuvieron agotados y no hace falta leer su historial.
        """
        agotados = select(MovimientoStock.producto_id).where(
            MovimientoStock.stock_resultante <= 0
        )
        filas = self.db.execute(
            select(
                MovimientoStock.producto_id,
                MovimientoStock.fecha,
                MovimientoStock.stock_resultante,
            )
            .where(MovimientoStock.producto_id.in_(agotados))
            .order_by(MovimientoStock.fecha, MovimientoStock.id)
        ).all()
        por_producto: dict[int, list[tuple[datetime, int]]] = defaultdict(list)
        for producto_id, fecha, stock in filas:
            por_producto[producto_id].append((a_utc(fecha), stock))
        return por_producto

    @staticmethod
    def _dias_con_stock(
        producto: Producto,
        movimientos: Sequence[tuple[datetime, int]],
        inicio: datetime,
        fin: datetime,
    ) -> float:
        """
        Días de [inicio, fin) en que el producto existía y tenía stock.

        Antes del primer movimiento registrado se asume que había stock.
        """
        inicio = max(inicio, a_utc(producto.created_at))
        if inicio >= fin:
            return 0.0

        def segundos(a: datetime, b: datetime) -> float:
            return max(0.0, (min(b, fin) - max(a, inicio)).total_seconds())

        agotado = 0.0
        desde_cero: Optional[datetime] = None
        for fecha, stock in movimientos:
            if stock <= 0 and desde_cero is None:
                desde_cero = fecha
            elif stock > 0 and desde_cero is not None:
                agotado += segundos(desde_cero, fecha)
                desde_cero = None
        if desde_cero is not None:
            agotado += segundos(desde_cero, fin)
        return max(0.0, (fin - inicio).total_seconds() - agotado) / _UN_DIA

    def _ritmo(self, unidades: int, dias: float) -> float:
        return unidades / max(dias, self.MIN_DIAS)

    # ------------------------------------------------------------------
    # Construcción de filas
    # ------------------------------------------------------------------
    def _tendencia(
        self, actual: float, anterior: float, unidades: int, dias_previos: float
    ) -> tuple[Tendencia, Optional[int]]:
        if dias_previos < self.MIN_DIAS:
            return Tendencia.NUEVA, None
        if unidades < 4:  # muy pocas ventas entre ambos periodos para opinar
            return Tendencia.ESTABLE, None
        if anterior == 0:
            return Tendencia.SUBE, None
        pct = round((actual - anterior) / anterior * 100)
        if pct >= self.UMBRAL_TENDENCIA:
            return Tendencia.SUBE, pct
        if pct <= -self.UMBRAL_TENDENCIA:
            return Tendencia.BAJA, pct
        return Tendencia.ESTABLE, pct

    def _fila(
        self,
        productos: Sequence[Producto],
        actual: dict[int, _Ventas],
        previo: dict[int, _Ventas],
        dias: dict[int, float],
        dias_previos: dict[int, float],
        inicio: datetime,
    ) -> RotacionItem:
        """Resume uno o varios productos (los colores de un modelo)."""
        ids = [p.id for p in productos]
        vacio = _Ventas()
        ahora = [actual.get(i, vacio) for i in ids]
        antes = [previo.get(i, vacio) for i in ids]
        unidades = sum(v.unidades for v in ahora)
        boletas = set().union(*(v.boletas for v in ahora))

        # El ritmo de un modelo es la suma del ritmo de sus colores.
        diaria = sum(self._ritmo(v.unidades, dias[i]) for i, v in zip(ids, ahora))
        diaria_previa = sum(
            self._ritmo(v.unidades, dias_previos[i]) for i, v in zip(ids, antes)
        )
        stock = sum(p.stock for p in productos)
        dias_stock = stock / diaria if diaria > 0 else None
        tendencia, variacion = self._tendencia(
            diaria,
            diaria_previa,
            unidades + sum(v.unidades for v in antes),
            max(dias_previos[i] for i in ids),
        )
        if unidades:
            rotacion = Rotacion.NORMAL  # provisional: ver _clasificar
        elif all(a_utc(p.created_at) > inicio for p in productos):
            rotacion = Rotacion.NUEVO
        else:
            rotacion = Rotacion.SIN_VENTAS

        p = productos[0]
        unico = len(productos) == 1
        return RotacionItem(
            clave=f"p{p.id}" if unico else f"m{min(ids)}",
            producto_id=p.id if unico else None,
            codigo=p.codigo if unico else None,
            nombre=p.nombre if unico else f"{p.marca} {p.modelo}",
            marca=p.marca,
            modelo=p.modelo,
            color=p.color if unico else None,
            stock=stock,
            unidades=unidades,
            veces_vendido=len(boletas),
            monto=sum((v.monto for v in ahora), _CERO),
            venta_diaria=round(diaria, 4),
            dias_disponibles=round(max(dias[i] for i in ids), 1),
            dias_stock=None if dias_stock is None else round(dias_stock, 1),
            tendencia=tendencia,
            variacion_pct=variacion,
            rotacion=rotacion,
            # En un modelo basta con que se acabe UNO de sus colores: el stock de
            # los demás no lo reemplaza.
            por_agotarse=any(
                v.unidades > 0
                and x.stock <= self._ritmo(v.unidades, dias[x.id]) * x.proveedor.dias_entrega
                for x, v in zip(productos, ahora)
            ),
            pocos_datos=0 < len(boletas) < 3,
            valor_stock=sum((x.precio_compra * x.stock for x in productos), _CERO),
        )

    @staticmethod
    def _clasificar(items: Iterable[RotacionItem]) -> None:
        """Marca el 20 % más veloz como rápida y el 30 % más lento como lenta."""
        vendidos = sorted((i for i in items if i.unidades), key=lambda i: -i.venta_diaria)
        if not vendidos:
            return
        n = len(vendidos)
        # Por valor de corte (no por posición), para que los empates queden juntos.
        rapido = vendidos[ceil(n * 0.2) - 1].venta_diaria
        lento = vendidos[min(n - 1, ceil(n * 0.7))].venta_diaria
        for i in vendidos:
            if i.venta_diaria >= rapido:
                i.rotacion = Rotacion.RAPIDA
            elif i.venta_diaria <= lento:
                i.rotacion = Rotacion.LENTA

    @staticmethod
    def _coincide(p: Producto, q: str) -> bool:
        texto = " ".join(
            filter(None, (p.nombre, p.codigo, p.marca, p.modelo, p.color))
        ).lower()
        return all(palabra in texto for palabra in q.lower().split())

    # ------------------------------------------------------------------
    # Reporte de rotación
    # ------------------------------------------------------------------
    def reporte(
        self,
        desde: date,
        hasta: date,
        agrupar: Agrupar = Agrupar.PRODUCTO,
        filtro: Optional[FiltroRotacion] = None,
        orden: OrdenRotacion = OrdenRotacion.VELOCIDAD,
        q: str = "",
        categoria: Optional[int] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> ReporteRotacion:
        """Reporte para [desde, hasta], días de Perú inclusive."""
        ahora = ahora_utc()
        if hasta < desde:
            raise RangoFechasInvalidoError()
        if (hasta - desde).days >= self.MAX_DIAS:
            raise RangoFechasInvalidoError("El rango no puede superar un año")
        inicio = inicio_dia_utc(desde)
        if inicio >= ahora:
            raise RangoFechasInvalidoError()
        fin = min(fin_dia_utc(hasta), ahora)
        # Periodo anterior de la misma duración, para la tendencia.
        inicio_previo = inicio - (fin - inicio)

        productos = self._productos()
        movs = self._movimientos()
        datos = (
            self._ventas(inicio, fin),
            self._ventas(inicio_previo, inicio),
            {
                p.id: self._dias_con_stock(p, movs.get(p.id, ()), inicio, fin)
                for p in productos
            },
            {
                p.id: self._dias_con_stock(p, movs.get(p.id, ()), inicio_previo, inicio)
                for p in productos
            },
            inicio,
        )

        # Agrupar (cada producto solo, o por marca + modelo).
        grupos: dict[object, list[Producto]] = defaultdict(list)
        for p in productos:
            modelo = (p.modelo or "").strip().lower()
            if agrupar == Agrupar.MODELO and modelo:
                grupos[(p.marca.strip().lower(), modelo)].append(p)
            else:
                grupos[p.id].append(p)

        filas = [(self._fila(g, *datos), g) for g in grupos.values()]
        items = [i for i, _ in filas]
        self._clasificar(items)

        # Sin stock no hay dinero parado: esos no cuentan como "sin ventas".
        parados = [i for i in items if i.rotacion == Rotacion.SIN_VENTAS and i.stock > 0]
        resumen = RotacionResumen(
            rapida=sum(i.rotacion == Rotacion.RAPIDA for i in items),
            por_agotarse=sum(i.por_agotarse for i in items),
            sin_ventas=len(parados),
            dinero_sin_movimiento=sum((i.valor_stock for i in parados), _CERO),
        )

        def visible(item: RotacionItem, grupo: list[Producto]) -> bool:
            if filtro == FiltroRotacion.POR_AGOTARSE:
                pasa = item.por_agotarse
            elif filtro == FiltroRotacion.SIN_VENTAS:
                pasa = item.rotacion == Rotacion.SIN_VENTAS and item.stock > 0
            else:
                pasa = filtro is None or item.rotacion.value == filtro.value
            return pasa and any(
                (categoria is None or p.categoria_id == categoria) and self._coincide(p, q)
                for p in grupo
            )

        def clave(item: RotacionItem) -> tuple:
            if filtro == FiltroRotacion.SIN_VENTAS:
                # Todas venden cero: lo útil es ver primero dónde hay más dinero.
                return (-item.valor_stock, item.nombre.lower())
            principal = {
                OrdenRotacion.VELOCIDAD: (-item.venta_diaria, -item.unidades),
                OrdenRotacion.UNIDADES: (-item.unidades, -item.venta_diaria),
                OrdenRotacion.MONTO: (-item.monto, -item.unidades),
                OrdenRotacion.DIAS_STOCK: (item.dias_stock is None, item.dias_stock or 0),
            }[orden]
            return (*principal, item.nombre.lower())

        visibles = sorted((f for f in filas if visible(*f)), key=lambda f: clave(f[0]))
        pagina = visibles[(page - 1) * page_size : page * page_size]
        for item, grupo in pagina:
            if len(grupo) > 1:
                item.variantes = sorted(
                    (self._fila([p], *datos) for p in grupo),
                    key=lambda v: -v.venta_diaria,
                )
        return ReporteRotacion(
            desde=desde,
            hasta=hasta,
            resumen=resumen,
            total=len(visibles),
            page=page,
            page_size=page_size,
            items=[i for i, _ in pagina],
            lineas_libres=self._lineas_libres(desde, hasta),
        )

    def _lineas_libres(self, desde: date, hasta: date) -> list[LineaLibreFrecuente]:
        """Productos escritos a mano en 2 o más boletas del periodo."""
        filas = self.db.execute(
            select(
                DetalleVenta.descripcion_libre,
                DetalleVenta.venta_id,
                DetalleVenta.cantidad,
                DetalleVenta.subtotal,
            )
            .join(Venta, Venta.id == DetalleVenta.venta_id)
            .where(
                Venta.anulada.is_(False),
                DetalleVenta.producto_id.is_(None),
                DetalleVenta.descripcion_libre.is_not(None),
                *filtro_dias(Venta.fecha, desde, hasta),
            )
        ).all()
        grupos: dict[str, tuple[str, _Ventas]] = {}
        for descripcion, venta_id, cantidad, subtotal in filas:
            limpio = " ".join(descripcion.split())
            _, v = grupos.setdefault(limpio.lower(), (limpio, _Ventas()))
            v.unidades += cantidad
            v.monto += Decimal(subtotal)
            v.boletas.add(venta_id)
        frecuentes = [
            LineaLibreFrecuente(
                descripcion=texto, veces=len(v.boletas), unidades=v.unidades, monto=v.monto
            )
            for texto, v in grupos.values()
            if len(v.boletas) >= 2
        ]
        return sorted(frecuentes, key=lambda f: (-f.veces, -f.unidades))[:10]

    # ------------------------------------------------------------------
    # Sugerencias de compra
    # ------------------------------------------------------------------
    def sugerencias(self, cobertura: int = 30, dias: int = 30) -> list[SugerenciaCompra]:
        """
        Qué pedir y cuánto:

            cantidad = venta diaria × (días de entrega + cobertura) − stock

        Incluye lo que se acabará pronto al ritmo actual (aunque supere su
        stock mínimo) y todo lo que está agotado o bajo el mínimo.
        """
        fin = ahora_utc()
        hoy = a_lima(fin).date()
        corto = inicio_dia_utc(hoy - timedelta(days=dias - 1))
        largo = inicio_dia_utc(hoy - timedelta(days=self.DIAS_RESPALDO - 1))
        ventas_corto = self._ventas(corto, fin)
        ventas_largo = self._ventas(largo, fin)
        movs = self._movimientos()
        vacio = _Ventas()

        resultado: list[SugerenciaCompra] = []
        for p in self._productos():
            historial = movs.get(p.id, ())
            ventas = ventas_corto.get(p.id, vacio)
            con_stock = self._dias_con_stock(p, historial, corto, fin)
            if con_stock < self.MIN_DIAS:
                # Casi siempre agotado en el periodo: sus ventas recientes no
                # reflejan la demanda, así que se mira más atrás.
                ventas = ventas_largo.get(p.id, vacio)
                con_stock = self._dias_con_stock(p, historial, largo, fin)
            diaria = self._ritmo(ventas.unidades, con_stock)
            dias_stock = p.stock / diaria if diaria > 0 else None
            entrega = p.proveedor.dias_entrega

            if dias_stock is not None and (p.stock <= 0 or dias_stock <= entrega):
                urgencia = Urgencia.HOY
            elif dias_stock is not None and dias_stock <= entrega + 7:
                urgencia = Urgencia.SEMANA
            elif p.stock <= p.stock_minimo:
                urgencia = Urgencia.ESPERAR
            else:
                continue

            # round: evita que 64.0000001 se convierta en 65.
            objetivo = ceil(round(diaria * (entrega + cobertura), 6))
            resultado.append(
                SugerenciaCompra(
                    producto_id=p.id,
                    codigo=p.codigo,
                    nombre=p.nombre,
                    marca=p.marca,
                    modelo=p.modelo,
                    color=p.color,
                    proveedor_id=p.proveedor_id,
                    proveedor=p.proveedor.nombre,
                    proveedor_telefono=p.proveedor.telefono,
                    dias_entrega=entrega,
                    stock=p.stock,
                    stock_minimo=p.stock_minimo,
                    venta_diaria=round(diaria, 4),
                    dias_stock=None if dias_stock is None else round(dias_stock, 1),
                    pocos_datos=0 < len(ventas.boletas) < 3,
                    urgencia=urgencia,
                    cantidad_sugerida=max(0, objetivo - p.stock),
                    costo_unitario=p.precio_compra,
                )
            )
        prioridad = {Urgencia.HOY: 0, Urgencia.SEMANA: 1, Urgencia.ESPERAR: 2}
        resultado.sort(
            key=lambda s: (prioridad[s.urgencia], -s.venta_diaria, s.nombre.lower())
        )
        return resultado
