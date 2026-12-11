"""
Sugerencias de combos a partir de las ventas reales.

1. MOVER: un producto parado junto a un "gancho" que se vende bien y tiene stock
   de sobra. La rebaja sale solo del producto parado y nunca baja de su costo,
   así que vender el combo no deja menos ganancia que vender el gancho solo.
2. JUNTOS: pares que los clientes ya compran en la misma boleta. No necesitan
   rebaja: basta con ofrecerlos juntos.
"""

from collections import Counter, defaultdict
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from itertools import combinations
from math import ceil

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.models.producto import Producto
from app.models.venta import DetalleVenta, Venta
from app.schemas.combos import Combo, ComboProducto, MotivoCombo, SugerenciasCombos
from app.schemas.rotacion import Rotacion, RotacionItem
from app.services.rotacion_service import RotacionService
from app.utils.fechas import filtro_dias, hoy_lima

_MEDIO = Decimal("0.50")


def _par(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a <= b else (b, a)


class CombosService:
    DIAS_RITMO = 90       # periodo para decir que algo sale o está parado
    DIAS_BOLETAS = 365    # periodo para ver qué se compra junto
    MIN_BOLETAS = 3       # menos que esto puede ser casualidad
    MAX_USOS = 3          # combos en que se repite un mismo gancho
    MAX_MOVER = 12
    MAX_JUNTOS = 6

    def __init__(self, db: Session) -> None:
        self.db = db

    def sugerir(self, descuento: int = 20) -> SugerenciasCombos:
        """`descuento`: % de rebaja sobre el producto parado."""
        hoy = hoy_lima()
        items = {
            i.producto_id: i
            for i in RotacionService(self.db).reporte(
                hoy - timedelta(days=self.DIAS_RITMO - 1), hoy, page_size=10**9
            ).items
        }
        productos = {
            p.id: p
            for p in self.db.scalars(
                select(Producto)
                .where(Producto.is_active.is_(True))
                .options(joinedload(Producto.categoria), joinedload(Producto.proveedor))
            )
        }
        self._contar_boletas(hoy)

        ganchos = [i for i in items.values() if self._es_gancho(i, productos[i.producto_id])]
        parados = sorted(
            (i for i in items.values() if self._es_parado(i)),
            key=lambda i: (-i.valor_stock, i.producto_id),
        )
        mover, omitidos = self._mover(parados, ganchos, productos, descuento)
        usados = {_par(c.gancho.producto_id, c.acompanante.producto_id) for c in mover}
        return SugerenciasCombos(
            mover=mover,
            juntos=self._juntos(items, productos, usados),
            omitidos=omitidos,
        )

    # ------------------------------------------------------------------
    # Clasificación
    # ------------------------------------------------------------------
    @staticmethod
    def _sobrante(item: RotacionItem, producto: Producto) -> int:
        """Unidades libres tras reservar lo que se vende mientras llega un pedido."""
        return item.stock - ceil(item.venta_diaria * producto.proveedor.dias_entrega)

    def _es_gancho(self, item: RotacionItem, producto: Producto) -> bool:
        return (
            item.rotacion in (Rotacion.RAPIDA, Rotacion.NORMAL)
            and not item.pocos_datos
            and producto.precio_compra > 0
            and self._sobrante(item, producto) > 0
        )

    def _es_parado(self, item: RotacionItem) -> bool:
        if item.stock <= 0:
            return False
        return item.rotacion == Rotacion.SIN_VENTAS or (
            item.rotacion == Rotacion.LENTA and (item.dias_stock or 0) > self.DIAS_RITMO
        )

    # ------------------------------------------------------------------
    # Qué se compra junto
    # ------------------------------------------------------------------
    def _contar_boletas(self, hoy) -> None:
        filas = self.db.execute(
            select(DetalleVenta.venta_id, DetalleVenta.producto_id, Producto.categoria_id)
            .join(Venta, Venta.id == DetalleVenta.venta_id)
            .join(Producto, Producto.id == DetalleVenta.producto_id)
            .where(
                Venta.anulada.is_(False),
                *filtro_dias(Venta.fecha, hoy - timedelta(days=self.DIAS_BOLETAS - 1), hoy),
            )
            .distinct()
        )
        boletas: dict[int, dict[int, int]] = defaultdict(dict)
        for venta_id, producto_id, categoria_id in filas:
            boletas[venta_id][producto_id] = categoria_id

        self.n_boletas = len(boletas)
        self.por_producto: Counter = Counter()
        self.por_par: Counter = Counter()
        self.por_categoria: Counter = Counter()
        self.por_par_categoria: Counter = Counter()
        for contenido in boletas.values():
            self.por_producto.update(contenido.keys())  # un dict sumaría sus valores
            self.por_categoria.update(set(contenido.values()))
            pares = list(combinations(sorted(contenido), 2))
            self.por_par.update(pares)
            self.por_par_categoria.update(
                {_par(contenido[a], contenido[b]) for a, b in pares}
            )

    def _afinidad(self, gancho: Producto, parado: Producto) -> tuple[float, MotivoCombo, int]:
        """(puntos, motivo, boletas que lo respaldan)."""
        juntas = self.por_par[_par(gancho.id, parado.id)]
        cats = self.por_par_categoria[_par(gancho.categoria_id, parado.categoria_id)]
        puntos = 0.0
        if cats >= self.MIN_BOLETAS:
            puntos += 2 * cats / self.por_categoria[parado.categoria_id]
        if juntas:
            return puntos + 1 + min(juntas, 4), MotivoCombo.JUNTOS, juntas
        if puntos:
            return puntos, MotivoCombo.CATEGORIAS, cats
        # Sin compras juntas: mejor que se complementen a que compitan.
        return 0.3 * (gancho.categoria_id != parado.categoria_id), MotivoCombo.GANCHO, 0

    # ------------------------------------------------------------------
    # Combos
    # ------------------------------------------------------------------
    @staticmethod
    def _precio_combo(gancho: Producto, parado: Producto, descuento: int) -> Decimal | None:
        """Precio redondeado a S/ 0.50, o None si no hay margen para rebajar."""
        normal = gancho.precio_venta + parado.precio_venta
        minimo = gancho.precio_venta + parado.precio_compra
        ideal = normal - parado.precio_venta * descuento / 100
        precio = (ideal / _MEDIO).to_integral_value(ROUND_FLOOR) * _MEDIO
        if precio < minimo:
            precio = (minimo / _MEDIO).to_integral_value(ROUND_CEILING) * _MEDIO
        return precio.quantize(Decimal("0.01")) if precio < normal else None

    def _mover(self, parados, ganchos, productos, descuento) -> tuple[list[Combo], int]:
        mas_veloz = max((g.venta_diaria for g in ganchos), default=0) or 1
        usos: Counter = Counter()
        modelos: set = set()
        combos: list[Combo] = []
        omitidos = 0
        for item in parados:
            parado = productos[item.producto_id]
            if not 0 < parado.precio_compra < parado.precio_venta:
                omitidos += 1
                continue
            # Un solo color por modelo, para que la lista sea variada.
            modelo = (parado.marca.lower(), (parado.modelo or parado.nombre).lower())
            if modelo in modelos or len(combos) >= self.MAX_MOVER:
                continue

            mejor = None
            for g in ganchos:
                gancho = productos[g.producto_id]
                if usos[gancho.id] >= self.MAX_USOS:
                    continue
                precio = self._precio_combo(gancho, parado, descuento)
                if precio is None:
                    continue
                puntos, motivo, boletas = self._afinidad(gancho, parado)
                # Algo muy barato no ayuda a vender algo caro: un gancho de menos
                # de ~14 % del precio del parado pierde puntos.
                precio_afin = min(1.0, 0.3 + 5 * float(gancho.precio_venta / parado.precio_venta))
                total = (
                    (1 + g.venta_diaria / mas_veloz) * (1 + puntos) * precio_afin
                    / (1 + usos[gancho.id])
                )
                if mejor is None or total > mejor[0]:
                    mejor = (total, g, gancho, precio, motivo, boletas)
            if mejor is None:
                continue
            _, g, gancho, precio, motivo, boletas = mejor
            usos[gancho.id] += 1
            modelos.add(modelo)
            combos.append(self._combo(
                g, gancho, item, parado, precio, motivo, boletas,
                min(item.stock, self._sobrante(g, gancho)),
            ))
        return combos, omitidos

    def _juntos(self, items, productos, usados) -> list[Combo]:
        combos = []
        for (a, b), juntas in sorted(self.por_par.items(), key=lambda x: (-x[1], x[0])):
            if juntas < self.MIN_BOLETAS or len(combos) >= self.MAX_JUNTOS:
                break
            if (a, b) in usados or a not in items or b not in items:
                continue
            # Coincidir más de lo que saldría por azar, no solo por ser populares.
            if juntas * self.n_boletas <= self.por_producto[a] * self.por_producto[b]:
                continue
            posibles = min(items[a].stock, items[b].stock)
            if posibles <= 0:
                continue
            if items[b].venta_diaria > items[a].venta_diaria:
                a, b = b, a
            combos.append(self._combo(
                items[a], productos[a], items[b], productos[b],
                productos[a].precio_venta + productos[b].precio_venta,
                MotivoCombo.JUNTOS, juntas, posibles,
            ))
        return combos

    @staticmethod
    def _combo(g, gancho, item, otro, precio, motivo, boletas, posibles) -> Combo:
        def ficha(i: RotacionItem, p: Producto) -> ComboProducto:
            return ComboProducto(
                producto_id=p.id, codigo=p.codigo, nombre=p.nombre, marca=p.marca,
                modelo=p.modelo, color=p.color, categoria=p.categoria.nombre,
                precio=p.precio_venta, stock=p.stock, venta_diaria=i.venta_diaria,
                valor_stock=i.valor_stock,
            )

        normal = gancho.precio_venta + otro.precio_venta
        ganancia = precio - gancho.precio_compra - otro.precio_compra
        return Combo(
            gancho=ficha(g, gancho),
            acompanante=ficha(item, otro),
            motivo=motivo,
            boletas=boletas,
            precio_normal=normal,
            precio_combo=precio,
            ahorro=normal - precio,
            ganancia=ganancia,
            ganancia_extra=ganancia - (gancho.precio_venta - gancho.precio_compra),
            cantidad_posible=posibles,
        )
