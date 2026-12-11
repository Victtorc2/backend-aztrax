"""
Datos para los gráficos del panel de inicio.

Los agrupados por día, hora y mes se hacen en Python, en hora de Perú, para que
den lo mismo en SQLite (pruebas) y en MySQL (producción).
"""

from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models.categoria import Categoria
from app.models.producto import Producto
from app.models.venta import DetalleVenta, Venta
from app.schemas.dashboard import (
    ComparacionMensual,
    DiaComparado,
    GraficosDashboard,
    VentaCategoria,
    VentaDiaSemana,
    VentaHora,
    VentaMes,
)
from app.utils.fechas import a_lima, filtro_dias, hoy_lima

_CERO = Decimal("0.00")
SIN_REGISTRAR = "Escritos a mano"
OTRAS = "Otras categorías"


def _money(value) -> Decimal:
    return Decimal(value or 0).quantize(Decimal("0.01"))


def _sumar_meses(mes: date, n: int) -> date:
    """Primer día del mes que está `n` meses después (o antes, si es negativo)."""
    total = mes.year * 12 + mes.month - 1 + n
    return date(total // 12, total % 12 + 1, 1)


def _fin_mes(mes: date) -> date:
    return mes.replace(day=monthrange(mes.year, mes.month)[1])


class GraficosService:
    MESES = 12
    MAX_CATEGORIAS = 7

    def __init__(self, db: Session) -> None:
        self.db = db

    def obtener(self, mes: str | None = None) -> GraficosDashboard:
        """
        Con `mes` (YYYY-MM), semana/horas/categorías cubren ese mes; sin él, todo
        el histórico. La comparación y la evolución terminan en ese mes o, sin
        él, en el actual.
        """
        hoy = hoy_lima()
        if mes:
            anio, numero = map(int, mes.split("-"))
            base = date(anio, numero, 1)
            desde, hasta = base, min(_fin_mes(base), hoy)
        else:
            base = hoy.replace(day=1)
            desde, hasta = None, hoy

        primera = self.db.scalar(select(func.min(Venta.fecha)).where(Venta.anulada.is_(False)))
        primer_dia = a_lima(primera).date() if primera else None
        semana, horas = self._semana_y_horas(desde, hasta, primer_dia)
        return GraficosDashboard(
            comparacion=self._comparacion(base, hoy),
            meses=self._meses(base, primer_dia),
            semana=semana,
            horas=horas,
            categorias=self._categorias(desde, hasta),
        )

    def _ventas(self, desde: date | None, hasta: date):
        filas = self.db.execute(
            select(Venta.fecha, Venta.total).where(
                Venta.anulada.is_(False), *filtro_dias(Venta.fecha, desde, hasta)
            )
        )
        return [(a_lima(fecha), Decimal(total)) for fecha, total in filas]

    def _comparacion(self, mes: date, hoy: date) -> ComparacionMensual:
        """Acumulado día a día del mes frente al mes anterior."""
        previo = _sumar_meses(mes, -1)
        por_dia: dict[date, Decimal] = defaultdict(lambda: _CERO)
        for momento, total in self._ventas(previo, _fin_mes(mes)):
            por_dia[momento.date()] += total

        fin, fin_previo = _fin_mes(mes).day, _fin_mes(previo).day
        # Último día ya transcurrido del mes: 0 si todavía no empieza.
        corte = max(0, min(fin, (hoy - mes).days + 1))
        # Un mes completo se compara con el anterior completo aunque tengan
        # distinta cantidad de días.
        corte_previo = fin_previo if corte == fin else min(corte, fin_previo)

        dias, actual, anterior, a_la_fecha = [], _CERO, _CERO, _CERO
        for d in range(1, max(fin, fin_previo) + 1):
            if d <= corte:
                actual += por_dia[mes + timedelta(days=d - 1)]
            if d <= fin_previo:
                anterior += por_dia[previo + timedelta(days=d - 1)]
            if d == corte_previo:
                a_la_fecha = anterior
            dias.append(DiaComparado(
                dia=d,
                actual=actual if d <= corte else None,
                anterior=anterior if d <= fin_previo else None,
            ))
        return ComparacionMensual(
            mes=mes.strftime("%Y-%m"),
            mes_anterior=previo.strftime("%Y-%m"),
            completo=corte == fin,
            total_actual=actual,
            total_anterior_a_la_fecha=a_la_fecha,
            dias=dias,
        )

    def _meses(self, ultimo: date, primer_dia: date | None) -> list[VentaMes]:
        """Vendido y ganancia de hasta 12 meses, desde el primero con ventas."""
        if primer_dia is None or primer_dia > _fin_mes(ultimo):
            return []
        mes = max(_sumar_meses(ultimo, 1 - self.MESES), primer_dia.replace(day=1))
        costos = (
            select(
                DetalleVenta.venta_id,
                func.sum(DetalleVenta.costo_unitario * DetalleVenta.cantidad).label("costo"),
            )
            .group_by(DetalleVenta.venta_id)
            .subquery()
        )
        filas = self.db.execute(
            select(Venta.fecha, Venta.total, costos.c.costo)
            .outerjoin(costos, costos.c.venta_id == Venta.id)
            .where(Venta.anulada.is_(False), *filtro_dias(Venta.fecha, mes, _fin_mes(ultimo)))
        )
        acum: dict[str, list] = defaultdict(lambda: [_CERO, _CERO, 0])
        for fecha, total, costo in filas:
            fila = acum[a_lima(fecha).strftime("%Y-%m")]
            fila[0] += Decimal(total)
            fila[1] += Decimal(total) - Decimal(costo or 0)
            fila[2] += 1

        serie = []
        while mes <= ultimo:
            vendido, ganancia, ventas = acum[mes.strftime("%Y-%m")]
            serie.append(VentaMes(
                mes=mes.strftime("%Y-%m"), vendido=_money(vendido),
                ganancia=_money(ganancia), ventas=ventas,
            ))
            mes = _sumar_meses(mes, 1)
        return serie

    def _semana_y_horas(
        self, desde: date | None, hasta: date, primer_dia: date | None
    ) -> tuple[list[VentaDiaSemana], list[VentaHora]]:
        """Promedio vendido por día de la semana y boletas por hora."""
        # Los días anteriores a la primera venta bajarían el promedio sin razón.
        inicio = max(filter(None, (desde, primer_dia)), default=None)
        if primer_dia is None or inicio > hasta:
            return [], []

        # Cuántos lunes, martes, etc. hubo: los días sin ventas también cuentan.
        semanas, resto = divmod((hasta - inicio).days + 1, 7)
        veces = [semanas + ((d - inicio.weekday()) % 7 < resto) for d in range(7)]

        montos, boletas, horas = [_CERO] * 7, [0] * 7, defaultdict(int)
        for momento, total in self._ventas(inicio, hasta):
            montos[momento.weekday()] += total
            boletas[momento.weekday()] += 1
            horas[momento.hour] += 1

        semana = [
            VentaDiaSemana(
                dia=d, ventas=boletas[d],
                promedio=_money(montos[d] / veces[d]) if veces[d] else _CERO,
            )
            for d in range(7)
        ]
        if not horas:
            return [], []
        rango = range(min(horas), max(horas) + 1)
        return semana, [VentaHora(hora=h, ventas=horas[h]) for h in rango]

    def _categorias(self, desde: date | None, hasta: date) -> list[VentaCategoria]:
        """Vendido por categoría, de mayor a menor; las pequeñas se agrupan."""
        a_mano = DetalleVenta.producto_id.is_(None)
        filas = self.db.execute(
            select(
                Categoria.nombre,
                func.max(case((a_mano, 1), else_=0)),
                func.sum(DetalleVenta.subtotal),
                func.sum(DetalleVenta.cantidad),
            )
            .select_from(DetalleVenta)
            .join(Venta, Venta.id == DetalleVenta.venta_id)
            .outerjoin(Producto, Producto.id == DetalleVenta.producto_id)
            .outerjoin(Categoria, Categoria.id == Producto.categoria_id)
            .where(Venta.anulada.is_(False), *filtro_dias(Venta.fecha, desde, hasta))
            .group_by(Categoria.id, Categoria.nombre)
        ).all()
        items = sorted(
            (
                VentaCategoria(
                    nombre=SIN_REGISTRAR if libre else nombre or "Sin categoría",
                    monto=_money(monto), unidades=int(unidades or 0),
                )
                for nombre, libre, monto, unidades in filas
            ),
            key=lambda c: (-c.monto, c.nombre),
        )
        # Agrupar una sola categoría no ahorra espacio: se muestra tal cual.
        if len(items) > self.MAX_CATEGORIAS + 1:
            resto = items[self.MAX_CATEGORIAS:]
            items = items[: self.MAX_CATEGORIAS] + [VentaCategoria(
                nombre=OTRAS,
                monto=sum((c.monto for c in resto), _CERO),
                unidades=sum(c.unidades for c in resto),
            )]
        return items
