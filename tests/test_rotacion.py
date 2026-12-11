"""Rotación, sugerencias de compra, historial de stock y fechas de Perú."""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.session import SessionLocal
from app.models.categoria import Categoria
from app.models.movimiento_stock import MovimientoStock
from app.models.producto import Producto
from app.models.proveedor import Proveedor
from app.models.venta import DetalleVenta, Venta
from app.schemas.rotacion import Agrupar, FiltroRotacion, Rotacion, Tendencia, Urgencia
from app.services.dashboard_service import DashboardService
from app.services.rentabilidad_service import RentabilidadService
from app.services.rotacion_service import RotacionService
from app.utils.fechas import ahora_utc, hoy_lima


@pytest.fixture
def db(client):
    """Sesión cuyos datos se descartan: el resto de la suite no se entera."""
    with SessionLocal() as s:
        s.query(Producto).update({"is_active": False})  # aislar del seed
        yield s
        s.rollback()


class Fabrica:
    """Crea productos y ventas en el pasado."""

    def __init__(self, db):
        self.db = db
        self.n = 0
        self.cat = Categoria(nombre="Cat rotación")
        self.prov = Proveedor(nombre="Prov rotación", dias_entrega=7)
        db.add_all([self.cat, self.prov])
        db.flush()

    def producto(self, nombre, stock=50, hace=400, marca="M", minimo=0, **extra):
        self.n += 1
        p = Producto(
            codigo=f"R{self.n:04}", nombre=nombre, marca=marca,
            categoria=self.cat, proveedor=self.prov,
            precio_compra=Decimal(5), precio_venta=Decimal(10),
            stock=stock, stock_minimo=minimo, estado="disponible",
            created_at=ahora_utc() - timedelta(days=hace), **extra,
        )
        self.db.add(p)
        self.db.flush()
        return p

    def venta(self, p, cantidad, hace=0, anulada=False, fecha=None, libre=None):
        self.n += 1
        self.db.add(Venta(
            numero_boleta=f"ROT-{self.n}", metodo_pago="efectivo", anulada=anulada,
            fecha=fecha or ahora_utc() - timedelta(days=hace),
            subtotal=cantidad * 10, total=cantidad * 10,
            detalles=[DetalleVenta(
                producto_id=p.id if p else None, descripcion_libre=libre,
                cantidad=cantidad, precio=10, costo_unitario=5, subtotal=cantidad * 10,
            )],
        ))
        self.db.flush()

    def agotado_desde(self, p, hace):
        self.db.add(MovimientoStock(
            producto_id=p.id, tipo="venta", cantidad=-1, stock_resultante=0,
            fecha=ahora_utc() - timedelta(days=hace),
        ))
        self.db.flush()


@pytest.fixture
def f(db):
    return Fabrica(db)


def _reporte(db, dias=30, **kw):
    hoy = hoy_lima()
    return RotacionService(db).reporte(hoy - timedelta(days=dias - 1), hoy, **kw)


def _filas(reporte):
    return {i.nombre: i for i in reporte.items}


def test_lo_reciente_gana_a_lo_historico(db, f):
    viejo, nuevo = f.producto("Viejo"), f.producto("Nuevo", hace=60)
    f.venta(viejo, 118, hace=200)
    f.venta(viejo, 2, hace=5)
    f.venta(nuevo, 30, hace=5)
    f.venta(nuevo, 500, hace=3, anulada=True)
    r = _reporte(db)
    assert [i.nombre for i in r.items] == ["Nuevo", "Viejo"]
    assert r.items[0].unidades == 30
    assert r.items[0].venta_diaria == pytest.approx(1, abs=0.05)
    assert r.items[0].dias_stock == pytest.approx(50, abs=2)


def test_dias_agotado_no_cuentan(db, f):
    a, b = f.producto("Agotado", stock=0), f.producto("Siempre")
    f.venta(a, 20, hace=20)
    f.venta(b, 20, hace=20)
    f.agotado_desde(a, hace=20)
    filas = _filas(_reporte(db))
    assert filas["Agotado"].dias_disponibles == pytest.approx(9.5, abs=0.6)
    assert filas["Agotado"].venta_diaria > 2 * filas["Siempre"].venta_diaria


def test_producto_nuevo_se_mide_desde_su_alta_con_minimo(db, f):
    nuevo, suelto = f.producto("Nuevo", hace=10), f.producto("Suelto", hace=1)
    f.venta(nuevo, 20, hace=2)
    f.venta(suelto, 1, hace=0.5)
    filas = _filas(_reporte(db))
    assert filas["Nuevo"].venta_diaria == pytest.approx(2, abs=0.05)
    assert filas["Nuevo"].tendencia == Tendencia.NUEVA
    assert filas["Suelto"].venta_diaria == pytest.approx(1 / 7, abs=0.001)
    assert filas["Suelto"].pocos_datos


def test_tendencia_clasificacion_y_filtros(db, f):
    sube, baja = f.producto("Sube"), f.producto("Baja")
    f.producto("Quieto", stock=4)
    f.producto("Quieto sin stock", stock=0)
    f.producto("Recien", hace=2)
    f.venta(sube, 5, hace=40)
    f.venta(sube, 15, hace=5)
    f.venta(baja, 10, hace=40)
    f.venta(baja, 2, hace=5)
    r = _reporte(db)
    filas = _filas(r)
    assert filas["Sube"].tendencia == Tendencia.SUBE
    assert filas["Sube"].variacion_pct == 200
    assert filas["Baja"].tendencia == Tendencia.BAJA
    assert filas["Sube"].rotacion == Rotacion.RAPIDA
    assert filas["Baja"].rotacion == Rotacion.LENTA
    assert filas["Quieto"].rotacion == Rotacion.SIN_VENTAS
    assert filas["Recien"].rotacion == Rotacion.NUEVO
    assert r.resumen.sin_ventas == 1
    assert r.resumen.dinero_sin_movimiento == 20
    # La tarjeta y la lista que abre deben coincidir.
    for filtro, conteo in [
        (FiltroRotacion.SIN_VENTAS, r.resumen.sin_ventas),
        (FiltroRotacion.RAPIDA, r.resumen.rapida),
        (FiltroRotacion.POR_AGOTARSE, r.resumen.por_agotarse),
    ]:
        assert _reporte(db, filtro=filtro).total == conteo


def test_agrupar_por_modelo_suma_colores(db, f):
    rojo = f.producto("Señuelo rojo", marca="Rapala", modelo="X-Rap", color="Rojo")
    azul = f.producto("Señuelo azul", marca="rapala ", modelo="x-rap", color="Azul")
    otro = f.producto("Otro", modelo="Z")
    f.producto("Sin modelo")
    f.venta(rojo, 6, hace=3)
    f.venta(azul, 6, hace=3)
    f.venta(otro, 10, hace=3)
    assert _reporte(db).items[0].nombre == "Otro"
    r = _reporte(db, agrupar=Agrupar.MODELO)
    assert r.items[0].unidades == 12
    assert r.items[0].veces_vendido == 2
    assert {v.color for v in r.items[0].variantes} == {"Rojo", "Azul"}
    assert r.total == 3
    assert _reporte(db, agrupar=Agrupar.MODELO, q="rapala azul").total == 1
    # Un color agotado se avisa aunque el modelo tenga stock en otros.
    assert r.resumen.por_agotarse == 0
    rojo.stock = 0
    db.flush()
    modelo = _reporte(db, agrupar=Agrupar.MODELO).items[0]
    assert modelo.por_agotarse and modelo.stock == 50


def test_lineas_libres_repetidas(db, f):
    f.venta(None, 1, hace=3, libre="Plomo  chico")
    f.venta(None, 4, hace=2, libre="plomo chico")
    f.venta(None, 1, hace=2, libre="Única vez")
    libres = {x.descripcion.lower(): x for x in _reporte(db).lineas_libres}
    assert libres["plomo chico"].veces == 2
    assert libres["plomo chico"].unidades == 5
    assert "única vez" not in libres


def test_sugerencias_formula_y_urgencia(db, f):
    for nombre, stock in [("Rapido", 10), ("Pronto", 20), ("Sobra", 500)]:
        # 28 unidades en 14 días = 2 al día.
        f.venta(f.producto(nombre, stock=stock, hace=14), 28, hace=3)
    f.producto("Parado", stock=1, minimo=3)  # bajo el mínimo y sin ventas
    s = {x.nombre: x for x in RotacionService(db).sugerencias(cobertura=30)}
    assert "Sobra" not in s
    assert s["Rapido"].urgencia == Urgencia.HOY
    # 2 × (7 + 30) − 10. El producto cumple 14 días un instante después de
    # crearse, por lo que el techo puede dar una unidad menos.
    assert s["Rapido"].cantidad_sugerida in (63, 64)
    assert s["Pronto"].urgencia == Urgencia.SEMANA
    assert s["Parado"].urgencia == Urgencia.ESPERAR
    assert s["Parado"].cantidad_sugerida == 0


def test_agotado_hace_meses_conserva_su_demanda(db, f):
    p = f.producto("Agotado viejo", stock=0)
    f.venta(p, 60, hace=100)
    f.agotado_desde(p, hace=100)
    s = RotacionService(db).sugerencias()[0]
    assert s.urgencia == Urgencia.HOY
    assert s.cantidad_sugerida > 20


# --- Fechas -----------------------------------------------------------------
def test_venta_nocturna_cuenta_en_su_dia_de_peru(db, f):
    # 01:30 UTC del 11 de marzo = 20:30 del 10 de marzo en Perú.
    f.venta(f.producto("Noche"), 1, fecha=datetime(2024, 3, 11, 1, 30))
    dia, siguiente = date(2024, 3, 10), date(2024, 3, 11)
    serie = DashboardService(db).ventas_por_dia(dia, siguiente)
    assert [d.cantidad for d in serie] == [1, 0]
    reporte = RentabilidadService(db).reporte(dia, dia)
    assert reporte.resumen.unidades_vendidas == 1
    assert reporte.por_periodo[0].periodo == "2024-03-10"
    assert RentabilidadService(db).reporte(siguiente, siguiente).por_producto == []


@pytest.mark.parametrize("con_fecha", [True, False])
def test_venta_registrada_de_noche(client, auth, monkeypatch, con_fecha):
    """20:30 en Perú ya es el día siguiente en UTC; debe guardarse bien igual."""
    from app.services import venta_service

    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat("2026-11-10T20:30:00-05:00").astimezone(tz)

    monkeypatch.setattr(venta_service, "datetime", Reloj)
    body = {"items": [{"descripcion": "Nocturna", "precio": 8, "cantidad": 1}]}
    if con_fecha:
        body["fecha"] = "2026-11-10"
    venta = client.post("/ventas", headers=auth, json=body).json()
    assert venta["fecha"] == "2026-11-10T20:30:00-05:00"
    with SessionLocal() as s:
        assert s.get(Venta, venta["id"]).fecha == datetime(2026, 11, 11, 1, 30)


# --- Historial de stock ------------------------------------------------------
def test_historial_de_stock_cuadra(client, auth, seed):
    pid = client.post("/productos", headers=auth, json={
        "nombre": "Con historial", "marca": "H",
        "categoria_id": seed["categoria"]["id"], "proveedor_id": seed["proveedor"]["id"],
        "precio_compra": 5, "precio_venta": 10, "stock": 10, "stock_minimo": 2,
    }).json()["id"]

    def stock(accion, cantidad, producto=pid):
        return client.post(
            f"/productos/{producto}/stock", headers=auth,
            json={"accion": accion, "cantidad": cantidad},
        )

    def lineas(cantidad):
        return {"items": [{"producto_id": pid, "cantidad": cantidad}]}

    venta = client.post("/ventas", headers=auth, json=lineas(4)).json()["id"]
    assert client.put(f"/ventas/{venta}", headers=auth, json=lineas(1)).status_code == 200
    assert client.post(f"/ventas/{venta}/anular", headers=auth, json={}).status_code == 200
    assert stock("entrada", 5).json()["stock"] == 15
    assert stock("conteo", 2).json()["estado"] == "bajo_stock"
    client.put(f"/productos/{pid}", headers=auth, json={"stock": 8})
    client.put(f"/productos/{pid}", headers=auth, json={"stock": 8, "nombre": "Igual"})

    movs = client.get(f"/productos/{pid}/movimientos", headers=auth).json()[::-1]
    assert [(m["tipo"], m["cantidad"], m["stock_resultante"]) for m in movs] == [
        ("inicial", 10, 10), ("venta", -4, 6), ("edicion", 3, 9), ("anulacion", 1, 10),
        ("entrada", 5, 15), ("ajuste", -13, 2), ("ajuste", 6, 8),
    ]
    assert stock("entrada", 0).status_code == 422
    assert stock("conteo", -1).status_code == 422
    assert stock("entrada", 1, producto=99999).status_code == 404


def test_endpoints(client, auth, seed):
    assert client.get("/rotacion").status_code == 401
    assert client.get("/rotacion/sugerencias").status_code == 401
    r = client.get("/rotacion", headers=auth, params={"dias": 7, "page_size": 1})
    assert r.status_code == 200
    assert len(r.json()["items"]) == 1
    assert client.get("/rotacion/sugerencias", headers=auth).status_code == 200
    for rango in [
        {"desde": "2024-02-01", "hasta": "2024-01-01"},
        {"desde": "2020-01-01", "hasta": "2024-01-01"},
        {"desde": "2999-01-01"},
    ]:
        assert client.get("/rotacion", headers=auth, params=rango).status_code == 400


def test_dias_entrega_del_proveedor(client, auth):
    p = client.post("/proveedores", headers=auth, json={"nombre": "Prov entrega"}).json()
    assert p["dias_entrega"] == 7
    url = f"/proveedores/{p['id']}"

    def cambiar(valor):
        return client.put(url, headers=auth, json={"dias_entrega": valor})

    assert cambiar(3).json()["dias_entrega"] == 3
    assert cambiar(None).json()["dias_entrega"] == 3
    assert cambiar(-1).status_code == 422
