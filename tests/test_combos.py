"""Sugerencias de combos."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.models.categoria import Categoria
from app.models.venta import DetalleVenta, Venta
from app.schemas.combos import MotivoCombo
from app.services.combos_service import CombosService
from app.utils.fechas import ahora_utc
from tests.test_rotacion import Fabrica, db  # noqa: F401  (fixture)


@pytest.fixture
def f(db):  # noqa: F811
    db.query(Venta).update({"anulada": True})  # aislar de las demás pruebas
    return Fabrica(db)


def _boleta(f, *productos, hace=5, veces=1):
    for _ in range(veces):
        f.n += 1
        f.db.add(Venta(
            numero_boleta=f"CMB-{f.n}", metodo_pago="efectivo",
            fecha=ahora_utc() - timedelta(days=hace), subtotal=10, total=10,
            detalles=[DetalleVenta(producto_id=p.id, cantidad=1, precio=10,
                                   costo_unitario=5, subtotal=10) for p in productos],
        ))
    f.db.flush()


def _relleno(f):
    """Ventas sueltas sin stock: evitan que un producto activo quede como el más lento."""
    for i in range(3):
        _boleta(f, f.producto(f"Relleno {i}", stock=0))


def test_parado_con_gancho_y_precio_sin_perder(db, f):  # noqa: F811
    gancho, parado = f.producto("Gancho"), f.producto("Parado", stock=8)
    f.producto("Agotado", stock=0)
    f.producto("Recién llegado", hace=3)
    _boleta(f, gancho, veces=6)
    r = CombosService(db).sugerir(descuento=20)
    assert len(r.mover) == 1 and r.juntos == []
    c = r.mover[0]
    assert (c.gancho.nombre, c.acompanante.nombre) == ("Gancho", "Parado")
    assert c.motivo == MotivoCombo.GANCHO
    # 10 + 10 con 20 % menos en el parado.
    assert (c.precio_normal, c.precio_combo, c.ahorro) == (20, 18, 2)
    assert (c.ganancia, c.ganancia_extra) == (8, 3)
    assert c.cantidad_posible == 8


def test_nunca_baja_del_costo_y_omite_sin_margen(db, f):  # noqa: F811
    gancho = f.producto("Gancho")
    _boleta(f, gancho, veces=6)
    justo = f.producto("Justo")
    justo.precio_compra = Decimal("9.20")
    for nombre, costo in (("Sin costo", 0), ("Pierde", 11)):
        f.producto(nombre).precio_compra = Decimal(costo)
    db.flush()
    r = CombosService(db).sugerir(descuento=50)
    assert [c.acompanante.nombre for c in r.mover] == ["Justo"]
    assert r.mover[0].precio_combo == Decimal("19.50")  # mínimo 19.20
    assert r.mover[0].ganancia_extra == Decimal("0.30")
    assert r.omitidos == 2


def test_gancho_por_agotarse_no_se_usa(db, f):  # noqa: F811
    _boleta(f, f.producto("Casi agotado", stock=1), veces=30)
    f.producto("Parado")
    assert CombosService(db).sugerir().mover == []


def test_prefiere_lo_que_ya_se_compro_junto(db, f):  # noqa: F811
    veloz, afin = f.producto("Veloz"), f.producto("Afín")
    parado = f.producto("Parado")
    _relleno(f)
    _boleta(f, veloz, veces=12)
    _boleta(f, afin, veces=10)
    _boleta(f, afin, parado, hace=200, veces=2)
    c = CombosService(db).sugerir().mover[0]
    assert (c.gancho.nombre, c.motivo, c.boletas) == ("Afín", MotivoCombo.JUNTOS, 2)


def test_gancho_de_precio_comparable(db, f):  # noqa: F811
    barato, medio, caro = f.producto("Barato"), f.producto("Medio"), f.producto("Caro")
    medio.precio_venta, caro.precio_venta = Decimal(80), Decimal(600)
    _relleno(f)
    _boleta(f, barato, veces=12)
    _boleta(f, medio, veces=10)
    assert CombosService(db).sugerir().mover[0].gancho.nombre == "Medio"


def test_categorias_que_se_compran_juntas(db, f):  # noqa: F811
    veloz = f.producto("Veloz")
    f.cat = Categoria(nombre="Combo líneas")
    linea = f.producto("Línea")
    f.cat = Categoria(nombre="Combo carretes")
    carrete = f.producto("Carrete vendido")
    f.producto("Carrete parado")
    _relleno(f)
    _boleta(f, veloz, veces=12)
    _boleta(f, linea, carrete, veces=8)
    r = CombosService(db).sugerir()
    c = next(c for c in r.mover if c.acompanante.nombre == "Carrete parado")
    assert c.gancho.nombre == "Línea" and c.motivo == MotivoCombo.CATEGORIAS


def test_juntos_exige_tres_boletas_y_no_rebaja(db, f):  # noqa: F811
    a, b, c, d = (f.producto(n, stock=3) for n in "ABCD")
    _boleta(f, a, b, veces=3)
    _boleta(f, c, d, veces=2)
    _boleta(f, c, veces=4)
    _relleno(f)
    juntos = CombosService(db).sugerir().juntos
    assert len(juntos) == 1
    assert {juntos[0].gancho.nombre, juntos[0].acompanante.nombre} == {"A", "B"}
    assert juntos[0].ahorro == 0 and juntos[0].boletas == 3


def test_un_color_por_modelo_y_gancho_sin_repetir_demasiado(db, f):  # noqa: F811
    _boleta(f, f.producto("Gancho"), veces=6)
    for color in ("Rojo", "Azul"):
        f.producto("Señuelo", modelo="X", color=color)
    for i in range(5):
        f.producto(f"Parado {i}")
    nombres = [c.acompanante.nombre for c in CombosService(db).sugerir().mover]
    assert len(nombres) == 3 and nombres.count("Señuelo") == 1


def test_endpoint(client, auth):
    assert client.get("/rotacion/combos").status_code == 401
    assert client.get("/rotacion/combos", params={"descuento": 90}, headers=auth).status_code == 422
    r = client.get("/rotacion/combos", headers=auth)
    assert r.status_code == 200 and set(r.json()) == {"mover", "juntos", "omitidos"}
