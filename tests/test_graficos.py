"""Gráficos del panel de inicio."""

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.models.categoria import Categoria
from app.models.venta import Venta
from app.services import graficos_service
from app.services.graficos_service import OTRAS, SIN_REGISTRAR, GraficosService
from tests.test_rotacion import Fabrica, db  # noqa: F401  (fixture)


@pytest.fixture
def f(db):  # noqa: F811
    db.query(Venta).update({"anulada": True})  # aislar de las demás pruebas
    return Fabrica(db)


@pytest.fixture
def hoy(monkeypatch):
    """Fija el día actual: miércoles 14 de febrero de 2024."""
    monkeypatch.setattr(graficos_service, "hoy_lima", lambda: date(2024, 2, 14))


def _utc(texto):
    return datetime.fromisoformat(texto)


def test_comparacion_a_la_misma_fecha(db, f, hoy):  # noqa: F811
    p = f.producto("P")
    f.venta(p, 4, fecha=_utc("2024-01-10T15:00:00"))
    f.venta(p, 6, fecha=_utc("2024-01-20T15:00:00"))
    f.venta(p, 1, fecha=_utc("2024-02-01T04:59:59"))  # en Perú aún es 31 de enero
    f.venta(p, 5, fecha=_utc("2024-02-14T15:00:00"))
    f.venta(p, 99, fecha=_utc("2024-02-14T15:00:00"), anulada=True)
    c = GraficosService(db).obtener().comparacion
    assert (c.mes, c.mes_anterior, c.completo) == ("2024-02", "2024-01", False)
    assert c.total_actual == 50 and c.total_anterior_a_la_fecha == 40
    assert len(c.dias) == 31
    assert c.dias[13].actual == 50 and c.dias[14].actual is None
    assert c.dias[30].anterior == 110

    enero = GraficosService(db).obtener("2024-01").comparacion
    assert enero.completo and enero.total_actual == 110
    futuro = GraficosService(db).obtener("2024-05")
    assert all(d.actual is None for d in futuro.comparacion.dias)
    assert futuro.semana == futuro.horas == futuro.categorias == []


def test_mes_corto_completo_se_compara_con_el_anterior_completo(db, f, monkeypatch):  # noqa: F811
    monkeypatch.setattr(graficos_service, "hoy_lima", lambda: date(2024, 6, 1))
    p = f.producto("P")
    f.venta(p, 3, fecha=_utc("2024-01-31T15:00:00"))
    assert GraficosService(db).obtener("2024-02").comparacion.total_anterior_a_la_fecha == 30


def test_meses_continuos_con_ganancia_tras_descuento(db, f, hoy):  # noqa: F811
    p = f.producto("P")
    f.venta(p, 2, fecha=_utc("2023-12-05T15:00:00"))
    f.venta(p, 2, fecha=_utc("2024-02-05T15:00:00"))
    db.query(Venta).filter(Venta.fecha >= _utc("2024-01-01T00:00:00"), Venta.anulada.is_(False)).update(
        {"descuento": 3, "total": 17}
    )
    meses = GraficosService(db).obtener().meses
    assert [(m.mes, m.vendido, m.ganancia, m.ventas) for m in meses] == [
        ("2023-12", 20, 10, 1), ("2024-01", 0, 0, 0), ("2024-02", 17, 7, 1),
    ]
    f.venta(p, 1, fecha=_utc("2020-01-05T15:00:00"))
    assert len(GraficosService(db).obtener().meses) == 12


def test_promedio_semanal_y_horas_en_peru(db, f, hoy):  # noqa: F811
    p = f.producto("P")
    # Del jueves 1 al miércoles 14 de febrero: dos de cada día.
    f.venta(p, 3, fecha=_utc("2024-02-01T15:00:00"))  # jueves, 10:00
    f.venta(p, 5, fecha=_utc("2024-02-09T01:30:00"))  # jueves 8, 20:30 en Perú
    g = GraficosService(db).obtener("2024-02")
    assert [d.promedio for d in g.semana] == [0, 0, 0, Decimal(40), 0, 0, 0]
    assert g.semana[3].ventas == 2
    assert (g.horas[0].hora, g.horas[-1].hora) == (10, 20)
    assert len(g.horas) == 11 and sum(h.ventas for h in g.horas) == 2


def test_categorias_agrupa_las_pequenas_y_lo_escrito_a_mano(db, f, hoy):  # noqa: F811
    fecha = _utc("2024-02-05T15:00:00")
    for i in range(9):
        f.cat = Categoria(nombre=f"Gráfico {i}")
        f.venta(f.producto(f"P{i}"), 20 - i, fecha=fecha)
    f.venta(None, 30, fecha=fecha, libre="Plomo")
    cats = GraficosService(db).obtener().categorias
    assert [c.nombre for c in cats][:2] == [SIN_REGISTRAR, "Gráfico 0"]
    assert len(cats) == 8 and cats[-1].nombre == OTRAS
    assert sum(c.unidades for c in cats) == sum(range(12, 21)) + 30


def test_endpoint(client, auth):
    assert client.get("/dashboard/graficos").status_code == 401
    assert client.get("/dashboard/graficos", params={"mes": "2024-13"}, headers=auth).status_code == 422
    for params in ({}, {"mes": "2024-02"}, {"mes": "1000-01"}):
        r = client.get("/dashboard/graficos", params=params, headers=auth)
        assert r.status_code == 200
        assert set(r.json()) == {"comparacion", "meses", "semana", "horas", "categorias"}
