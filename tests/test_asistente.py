"""
Asistente de IA. Se usa el SDK real contra una API simulada: cada prueba define
qué "contesta" el modelo y se comprueba qué se le envía y qué cambia en el sistema.
"""

import json
from datetime import timedelta

import anthropic
import httpx2
import pytest

from app.core.config import settings
from app.core.security import hash_password
from app.db.session import SessionLocal
from app.models.asistente import AsistenteAccion, AsistenteConversacion, AsistenteUso
from app.repositories.user_repository import UserRepository
from app.services import asistente_service
from app.services.asistente_consultas import CONSULTAS
from app.utils.fechas import hoy_lima


def _sse(bloques: list[dict], stop: str) -> bytes:
    """Respuesta en streaming con la forma de la API."""
    eventos = [{"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "content": [],
        "model": "claude-sonnet-5-5", "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 1,
                  "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 10000},
    }}]
    for i, b in enumerate(bloques):
        if b["type"] == "text":
            inicio, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": b["text"]}
        elif b["type"] == "thinking":
            inicio = {"type": "thinking", "thinking": "", "signature": ""}
            delta = {"type": "signature_delta", "signature": b["signature"]}
        else:
            inicio = {"type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(b["input"])}
        eventos += [
            {"type": "content_block_start", "index": i, "content_block": inicio},
            {"type": "content_block_delta", "index": i, "delta": delta},
            {"type": "content_block_stop", "index": i},
        ]
    eventos += [
        {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
         "usage": {"output_tokens": 500}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in eventos).encode()


class ApiSimulada:
    def __init__(self) -> None:
        self.guion: list = []
        self.pedidos: list[dict] = []
        self.cabeceras: list = []
        self._n = 0

    def texto(self, texto: str, stop: str = "end_turn") -> None:
        self.guion.append(([{"type": "text", "text": texto}], stop))

    def usa(self, *llamadas: tuple[str, dict]) -> None:
        bloques: list[dict] = [{"type": "thinking", "signature": "firma=="}]
        for nombre, entrada in llamadas:
            self._n += 1
            bloques.append(
                {"type": "tool_use", "id": f"toolu_{id(self)}_{self._n}",
                 "name": nombre, "input": entrada}
            )
        self.guion.append((bloques, "tool_use"))

    def error(self, codigo: int, tipo: str) -> None:
        self.guion.append((codigo, tipo))

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.pedidos.append(json.loads(request.content))
        self.cabeceras.append(request.headers)
        a, b = self.guion.pop(0)
        if isinstance(a, int):
            return httpx2.Response(
                a, json={"type": "error", "error": {"type": b, "message": "x"}}
            )
        return httpx2.Response(
            200, content=_sse(a, b), headers={"content-type": "text/event-stream"}
        )


@pytest.fixture
def api(client, monkeypatch) -> ApiSimulada:
    simulada = ApiSimulada()
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "clave-de-prueba")
    monkeypatch.setattr(settings, "ASISTENTE_PREGUNTAS_DIA", 1000)
    monkeypatch.setattr(asistente_service, "crear_cliente", lambda: anthropic.Anthropic(
        api_key="clave-de-prueba", max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(simulada)),
    ))
    return simulada


@pytest.fixture
def preguntar(client, auth):
    def _preguntar(mensaje: str, conversacion_id=None) -> list[dict]:
        r = client.post("/asistente/mensajes", headers=auth, json={
            "mensaje": mensaje, "conversacion_id": conversacion_id,
        })
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/event-stream")
        return [json.loads(x[6:]) for x in r.text.split("\n\n") if x.startswith("data: ")]

    return _preguntar


@pytest.fixture
def producto(client, auth, seed) -> dict:
    """Un producto propio, para no alterar el stock que usan otras pruebas."""
    r = client.post("/productos", headers=auth, json={
        "nombre": "Carrete 100%_IA", "marca": "Shimano", "color": "Rojo",
        "categoria_id": seed["categoria"]["id"], "proveedor_id": seed["proveedor"]["id"],
        "precio_compra": 60, "precio_venta": 100, "stock": 10, "stock_minimo": 2,
    })
    yield r.json()
    # La BD es compartida: un nombre con "%" confundiría a las pruebas de búsqueda.
    client.put(f"/productos/{r.json()['id']}", headers=auth, json={"nombre": "Carrete IA"})
    client.delete(f"/productos/{r.json()['id']}", headers=auth)


def _acciones(eventos: list[dict]) -> list[dict]:
    return [e["accion"] for e in eventos if e["tipo"] == "accion"]


def _resultado(pedido: dict, i: int = 0) -> dict:
    bloque = pedido["messages"][-1]["content"][i]
    assert bloque["type"] == "tool_result"
    return {**bloque, "content": json.loads(bloque["content"])}


def _stock(client, auth, producto) -> int:
    return client.get(f"/productos/{producto['id']}", headers=auth).json()["stock"]


# ---------------------------------------------------------------------------
# Acceso
# ---------------------------------------------------------------------------
def test_requiere_sesion(client):
    assert client.get("/asistente/estado").status_code == 401
    assert client.post("/asistente/mensajes", json={"mensaje": "hola"}).status_code == 401
    assert client.post("/asistente/acciones/1/confirmar").status_code == 401


def test_sin_clave_queda_apagado(client, auth, monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    assert client.get("/asistente/estado", headers=auth).json()["activo"] is False
    r = client.post("/asistente/mensajes", headers=auth, json={"mensaje": "hola"})
    assert r.status_code == 503


def test_tope_diario_no_guarda_nada(client, auth, api, monkeypatch):
    monkeypatch.setattr(settings, "ASISTENTE_PREGUNTAS_DIA", 0)
    antes = client.get("/asistente/conversaciones", headers=auth).json()
    r = client.post("/asistente/mensajes", headers=auth, json={"mensaje": "hola"})
    assert r.status_code == 429
    assert api.pedidos == []
    assert client.get("/asistente/conversaciones", headers=auth).json() == antes


def test_otro_usuario_no_ve_ni_confirma(client, api, preguntar, producto):
    api.usa(("preparar_venta", {"items": [{"producto_id": producto["id"], "cantidad": 1}]}))
    api.texto("Lista.")
    eventos = preguntar("vende uno")
    conversacion, accion = eventos[0]["conversacion_id"], _acciones(eventos)[0]["id"]

    db = SessionLocal()
    if not UserRepository(db).exists_by_email("otro@sistema.com"):
        UserRepository(db).create("Otro", "otro@sistema.com", hash_password("otro12345"))
    db.close()
    token = client.post("/auth/login", json={
        "correo": "otro@sistema.com", "password": "otro12345",
    }).json()["access_token"]
    otro = {"Authorization": f"Bearer {token}"}

    assert client.get(f"/asistente/conversaciones/{conversacion}", headers=otro).status_code == 404
    assert client.post(f"/asistente/acciones/{accion}/confirmar", headers=otro).status_code == 404
    assert client.delete(
        f"/asistente/conversaciones/{conversacion}", headers=otro
    ).status_code == 404


# ---------------------------------------------------------------------------
# Conversación
# ---------------------------------------------------------------------------
def test_pedido_a_la_api(client, auth, api, preguntar):
    api.texto("¡Hola!")
    eventos = preguntar("hola 🎣")
    assert [e["tipo"] for e in eventos] == ["inicio", "texto"]

    p = api.pedidos[0]
    assert p["model"] == "claude-sonnet-5-5"
    assert p["thinking"]["type"] == "adaptive"
    assert p["fallbacks"] == "default"
    assert "temperature" not in p
    assert "server-side-fallback-2026-07-01" in api.cabeceras[0]["anthropic-beta"]
    assert "thinking-binding-controls-2026-08-01" in api.cabeceras[0]["anthropic-beta"]
    contexto, mensaje = p["messages"][0]["content"]
    assert str(hoy_lima()) in contexto["text"]
    assert mensaje["text"] == "hola 🎣"

    vista = client.get(
        f"/asistente/conversaciones/{eventos[0]['conversacion_id']}", headers=auth
    ).json()
    assert [(m["rol"], m["partes"][0]["texto"]) for m in vista["mensajes"]] == [
        ("usuario", "hola 🎣"), ("asistente", "¡Hola!"),
    ]


def test_el_historial_solo_crece(api, preguntar, producto):
    """El modelo exige recibir lo anterior idéntico, con su razonamiento firmado."""
    api.usa(("buscar_productos", {"texto": "carrete"}))
    api.texto("Hay uno.")
    conversacion = preguntar("¿qué carretes hay?")[0]["conversacion_id"]
    api.texto("Sí.")
    preguntar("¿seguro?", conversacion)

    for anterior, siguiente in zip(api.pedidos, api.pedidos[1:]):
        assert siguiente["messages"][: len(anterior["messages"])] == anterior["messages"]
        assert siguiente["tools"] == anterior["tools"]
        assert siguiente["system"] == anterior["system"]
    pensamiento = api.pedidos[1]["messages"][1]["content"][0]
    assert pensamiento == {"type": "thinking", "thinking": "", "signature": "firma=="}
    assert "parsed_output" not in json.dumps(api.pedidos[-1])


def test_error_de_la_api_se_explica_y_libera_el_chat(api, preguntar):
    api.error(402, "billing_error")
    eventos = preguntar("hola")
    assert eventos[-1]["tipo"] == "error" and "saldo" in eventos[-1]["mensaje"]
    api.texto("Ya funciona.")
    assert preguntar("¿y ahora?", eventos[0]["conversacion_id"])[-1]["texto"] == "Ya funciona."


def test_conversacion_ocupada(client, auth, api, preguntar):
    api.texto("Hola")
    conversacion = preguntar("hola")[0]["conversacion_id"]
    db = SessionLocal()
    c = db.get(AsistenteConversacion, conversacion)
    c.ocupada_hasta = c.actualizada_at + timedelta(minutes=3)
    db.commit()
    db.close()
    r = client.post("/asistente/mensajes", headers=auth, json={
        "mensaje": "otra", "conversacion_id": conversacion,
    })
    assert r.status_code == 409


def test_costo_acumulado(api, preguntar):
    db = SessionLocal()
    uso = db.get(AsistenteUso, hoy_lima())
    antes = uso.costo_usd if uso else 0
    api.texto("Hola")
    preguntar("hola")
    db.expire_all()
    # 1000×2 + 500×10 + 2000×2.5 + 10000×0.1, por millón
    assert float(db.get(AsistenteUso, hoy_lima()).costo_usd - antes) == pytest.approx(0.013)
    db.close()


def test_deja_de_consultar_tras_el_maximo_de_pasos(api, preguntar):
    for _ in range(asistente_service.MAX_PASOS - 1):
        api.usa(("categorias_y_proveedores", {}))
    api.texto("Hasta aquí llegué.")
    assert preguntar("da vueltas")[-1]["texto"] == "Hasta aquí llegué."
    assert api.pedidos[-1]["tool_choice"] == {"type": "none"}
    assert api.pedidos[-2]["tool_choice"] == {"type": "auto"}


def test_eliminar_conversacion(client, auth, api, preguntar, producto):
    api.usa(("preparar_venta", {"items": [{"producto_id": producto["id"], "cantidad": 1}]}))
    api.texto("Lista.")
    conversacion = preguntar("vende uno")[0]["conversacion_id"]
    ruta = f"/asistente/conversaciones/{conversacion}"
    assert client.delete(ruta, headers=auth).status_code == 204
    assert client.get(ruta, headers=auth).status_code == 404


# ---------------------------------------------------------------------------
# Consultas
# ---------------------------------------------------------------------------
def test_todas_las_consultas_responden(client, auth, api, preguntar, producto):
    client.post("/ventas", headers=auth, json={
        "items": [{"producto_id": producto["id"], "cantidad": 2}, {
            "descripcion": "Anzuelos", "precio": 5, "cantidad": 1}],
        "descuento": 5, "descuento_tipo": "monto",
    })
    hoy = str(hoy_lima())
    rango = {"desde": hoy[:8] + "01", "hasta": hoy}
    entradas = {
        "buscar_productos": {"texto": "carrete shimano"}, "resumen_ventas": rango,
        "productos_vendidos": rango, "ganancias": rango, "dinero": rango,
        "buscar_clientes": {"nombre": "ana"},
    }
    api.usa(*[(n, entradas.get(n, {})) for n in CONSULTAS])
    api.texto("Listo.")
    eventos = preguntar("revisa todo")
    assert sum(e["tipo"] == "paso" for e in eventos) == len(CONSULTAS)
    r = {n: _resultado(api.pedidos[1], i) for i, n in enumerate(CONSULTAS)}
    assert not [n for n, x in r.items() if x["is_error"]], r

    resumen = client.get("/dashboard/graficos", headers=auth).json()["meses"][-1]
    assert r["resumen_ventas"]["content"]["total_vendido"] == float(resumen["vendido"])
    assert r["ganancias"]["content"]["ganancia"] == float(resumen["ganancia"])


def test_busqueda_por_palabras_y_comodines(api, preguntar, producto):
    api.usa(
        ("buscar_productos", {"texto": "rojo carrete"}),
        ("buscar_productos", {"texto": "100%_ia"}),
        ("buscar_productos", {"texto": "%"}),
    )
    api.texto("Listo.")
    preguntar("busca")
    ids = [
        [p["producto_id"] for p in _resultado(api.pedidos[1], i)["content"]["productos"]]
        for i in range(3)
    ]
    assert ids == [[producto["id"]]] * 3  # "%" es un texto, no "cualquier cosa"


def test_datos_invalidos_vuelven_como_error(api, preguntar):
    api.usa(
        ("resumen_ventas", {"desde": "2026-02-10", "hasta": "2026-02-01"}),
        ("preparar_venta", {"items": []}),
        ("no_existe", {}),
    )
    api.texto("Perdón.")
    eventos = preguntar("algo raro")
    assert _acciones(eventos) == []
    assert all(_resultado(api.pedidos[1], i)["is_error"] for i in range(3))


def test_no_envia_datos_privados_de_clientes(client, auth, api, preguntar, producto):
    cliente = client.post("/clientes", headers=auth, json={
        "nombre": "Rosa Privada", "documento": "70809011", "telefono": "955444333",
    }).json()
    client.post("/ventas", headers=auth, json={
        "items": [{"producto_id": producto["id"], "cantidad": 3}],
        "tipo_pago": "credito", "cliente_id": cliente["id"],
    })
    api.usa(("buscar_clientes", {"nombre": "rosa"}))
    api.usa(
        ("preparar_abono", {"cliente_id": cliente["id"], "monto": 120}),
        ("preparar_abono", {"cliente_id": cliente["id"], "monto": 9999}),
    )
    api.texto("Lista.")
    eventos = preguntar("Rosa pagó 120")

    enviado = json.dumps(api.pedidos[-1]["messages"])
    assert "Rosa Privada" in enviado
    for privado in ("70809011", "955444333", "300", "180"):
        assert privado not in enviado
    # La tarjeta sí muestra la deuda al usuario.
    accion = _acciones(eventos)[0]
    datos = {d["etiqueta"]: d["valor"] for d in accion["tarjeta"]["datos"]}
    assert (datos["Debe ahora"], datos["Quedará debiendo"]) == ("S/ 300.00", "S/ 180.00")

    r = client.post(f"/asistente/acciones/{accion['id']}/confirmar", headers=auth).json()
    assert r["estado"] == "ejecutada"
    cuenta = client.get(f"/clientes/{cliente['id']}", headers=auth).json()
    assert float(cuenta["deuda_total"]) == 180


# ---------------------------------------------------------------------------
# Acciones
# ---------------------------------------------------------------------------
def test_venta_solo_se_registra_al_confirmar(client, auth, api, preguntar, producto):
    api.usa(("preparar_venta", {
        "items": [{"producto_id": producto["id"], "cantidad": 1},
                  {"producto_id": producto["id"], "cantidad": 2}],
        "metodo_pago": "yape", "descuento": 10, "descuento_es_porcentaje": True,
    }))
    api.texto("Revisa la tarjeta.")
    eventos = preguntar("vende 3 carretes con 10 % por yape")
    accion = _acciones(eventos)[0]
    assert accion["estado"] == "pendiente"
    assert accion["tarjeta"]["total"] == "S/ 270.00"
    assert len(accion["tarjeta"]["lineas"]) == 1
    assert _stock(client, auth, producto) == 10
    assert "NO está registrado" in _resultado(api.pedidos[1])["content"]["estado"]

    ruta = f"/asistente/acciones/{accion['id']}"
    r = client.post(f"{ruta}/confirmar", headers=auth).json()
    assert r["estado"] == "ejecutada"
    assert "ia" not in r["resultado"]
    assert _stock(client, auth, producto) == 7
    venta = client.get(
        r["resultado"]["enlace"]["ruta"].replace("/boleta", ""), headers=auth
    ).json()
    assert (float(venta["total"]), venta["metodo_pago"]) == (270, "yape")

    # Pulsar dos veces no vende dos veces.
    assert client.post(f"{ruta}/confirmar", headers=auth).status_code == 409
    assert client.post(f"{ruta}/cancelar", headers=auth).status_code == 409
    assert _stock(client, auth, producto) == 7

    # El modelo se entera en el siguiente mensaje, una sola vez.
    conversacion = eventos[0]["conversacion_id"]
    for esperado in (True, False):
        api.texto("ok")
        preguntar("gracias", conversacion)
        contexto = api.pedidos[-1]["messages"][-1]["content"][0]["text"]
        assert (venta["numero_boleta"] in contexto) is esperado


def test_no_ejecuta_si_cambio_el_precio(client, auth, api, preguntar, producto):
    api.usa(("preparar_venta", {"items": [{"producto_id": producto["id"], "cantidad": 1}]}))
    api.texto("Lista.")
    accion = _acciones(preguntar("vende uno"))[0]
    client.put(f"/productos/{producto['id']}", headers=auth, json={"precio_venta": 150})
    r = client.post(f"/asistente/acciones/{accion['id']}/confirmar", headers=auth).json()
    assert r["estado"] == "fallida" and "Cambió" in r["resultado"]["texto"]
    assert _stock(client, auth, producto) == 10


def test_no_ejecuta_una_tarjeta_vieja(client, auth, api, preguntar, producto):
    api.usa(("preparar_stock", {
        "producto_id": producto["id"], "accion": "entrada", "cantidad": 5,
    }))
    api.texto("Lista.")
    accion = _acciones(preguntar("llegaron 5"))[0]
    db = SessionLocal()
    a = db.get(AsistenteAccion, accion["id"])
    a.creada_at = a.creada_at - timedelta(hours=2)
    db.commit()
    db.close()
    r = client.post(f"/asistente/acciones/{accion['id']}/confirmar", headers=auth).json()
    assert r["estado"] == "fallida"
    assert _stock(client, auth, producto) == 10


def test_venta_rechazada_si_no_hay_stock(api, preguntar, producto):
    api.usa(("preparar_venta", {"items": [
        {"producto_id": producto["id"], "cantidad": 6},
        {"producto_id": producto["id"], "cantidad": 6},
    ]}))
    api.texto("No alcanza.")
    assert _acciones(preguntar("vende 12")) == []
    assert "Stock insuficiente" in _resultado(api.pedidos[1])["content"]["error"]


def test_una_correccion_reemplaza_la_tarjeta(client, auth, api, preguntar, producto):
    item = {"producto_id": producto["id"]}
    api.usa(("preparar_venta", {"items": [{**item, "cantidad": 1}]}))
    api.texto("Lista.")
    eventos = preguntar("vende uno")
    primera = _acciones(eventos)[0]["id"]
    api.usa(("preparar_venta", {"items": [{**item, "cantidad": 2}]}))
    api.texto("Corregida.")
    acciones = _acciones(preguntar("mejor dos", eventos[0]["conversacion_id"]))
    assert [(a["id"] == primera, a["estado"]) for a in acciones] == [
        (True, "cancelada"), (False, "pendiente"),
    ]
    assert client.post(
        f"/asistente/acciones/{primera}/confirmar", headers=auth
    ).status_code == 409


def test_varias_tarjetas_en_un_mismo_mensaje(client, auth, api, preguntar, producto, seed):
    api.usa(
        ("preparar_stock", {"producto_id": producto["id"], "accion": "conteo", "cantidad": 4}),
        ("preparar_precio", {"producto_id": producto["id"], "precio_venta": 55.5}),
        ("preparar_gasto", {"monto": 35.9, "descripcion": "Luz", "categoria": "servicio"}),
        ("preparar_cliente", {"nombre": "Cliente IA", "telefono": "900111222"}),
        ("preparar_producto", {
            "nombre": "Caña IA", "marca": "Daiwa", "categoria_id": seed["categoria"]["id"],
            "proveedor_id": seed["proveedor"]["id"], "precio_compra": 10, "precio_venta": 20,
            "stock": 3,
        }),
    )
    api.texto("Cinco tarjetas.")
    eventos = preguntar("haz todo esto")
    acciones = _acciones(eventos)
    assert len(acciones) == 5
    assert "por debajo del costo" in acciones[1]["tarjeta"]["aviso"]
    for a in acciones:
        r = client.post(f"/asistente/acciones/{a['id']}/confirmar", headers=auth).json()
        assert r["estado"] == "ejecutada", r

    p = client.get(f"/productos/{producto['id']}", headers=auth).json()
    assert (p["stock"], float(p["precio_venta"])) == (4, 55.5)
    gasto = client.get("/gastos", headers=auth).json()[0]
    assert (float(gasto["monto"]), gasto["descripcion"]) == (35.9, "Luz")

    # Al reabrir el chat, las tarjetas conservan su resultado.
    vista = client.get(
        f"/asistente/conversaciones/{eventos[0]['conversacion_id']}", headers=auth
    ).json()
    partes = vista["mensajes"][1]["partes"]
    assert [x["tipo"] for x in partes] == ["accion"] * 5 + ["texto"]
    assert all(x["accion"]["estado"] == "ejecutada" for x in partes[:5])

    nuevo = client.get("/productos", headers=auth, params={"search": "Caña IA"}).json()
    nuevo = nuevo["items"] if isinstance(nuevo, dict) else nuevo
    client.delete(f"/productos/{nuevo[0]['id']}", headers=auth)


def test_anular_y_cancelar(client, auth, api, preguntar, producto):
    venta = client.post("/ventas", headers=auth, json={
        "items": [{"producto_id": producto["id"], "cantidad": 4}],
    }).json()
    api.usa(("preparar_anulacion", {"boleta": venta["numero_boleta"], "motivo": "Devolución"}))
    api.texto("Lista.")
    accion = _acciones(preguntar("anula esa boleta"))[0]
    assert accion["tarjeta"]["peligro"] is True
    r = client.post(f"/asistente/acciones/{accion['id']}/cancelar", headers=auth).json()
    assert r["estado"] == "cancelada"
    assert _stock(client, auth, producto) == 6

    api.usa(("preparar_anulacion", {"boleta": venta["numero_boleta"], "motivo": "Devolución"}))
    api.texto("Lista.")
    accion = _acciones(preguntar("ahora sí"))[0]
    client.post(f"/asistente/acciones/{accion['id']}/confirmar", headers=auth)
    assert _stock(client, auth, producto) == 10


def test_caja(client, auth, api, preguntar):
    if client.get("/caja/actual", headers=auth).status_code == 200:
        client.post("/caja/cerrar", headers=auth, json={"monto_declarado": 0})

    def hacer(entrada: dict) -> dict:
        api.usa(("preparar_caja", entrada))
        api.texto("Lista.")
        accion = _acciones(preguntar("caja"))[0]
        r = client.post(f"/asistente/acciones/{accion['id']}/confirmar", headers=auth).json()
        assert r["estado"] == "ejecutada", r
        return accion["tarjeta"]

    hacer({"accion": "abrir", "monto": 100})
    hacer({"accion": "egreso", "monto": 20, "motivo": "Pasaje"})
    assert hacer({"accion": "cerrar", "monto": 75})["aviso"] == "Faltan S/ 5.00."


# ---------------------------------------------------------------------------
# Finales poco comunes
# ---------------------------------------------------------------------------
def test_llamada_cortada_no_se_ejecuta(api, preguntar, producto):
    api.usa(("preparar_venta", {"items": [{"producto_id": producto["id"], "cantidad": 1}]}))
    api.guion[0] = (api.guion[0][0], "max_tokens")
    eventos = preguntar("vende uno")
    assert _acciones(eventos) == [] and eventos[-1]["tipo"] == "error"
    api.texto("Sigo aquí.")
    assert preguntar("¿sigues?", eventos[0]["conversacion_id"])[-1]["texto"] == "Sigo aquí."
    assert "tool_use" not in json.dumps(api.pedidos[-1]["messages"])


def test_respuesta_rechazada(api, preguntar):
    api.texto("", "refusal")
    assert preguntar("algo indebido")[-1]["tipo"] == "error"


def test_si_otro_modelo_toma_la_respuesta_solo_queda_el_texto_previo():
    class Bloque(dict):
        def to_dict(self, mode):
            return dict(self)

    class Respuesta:
        content = [
            Bloque(type="thinking", thinking="", signature="a"),
            Bloque(type="text", text="Veamos", parsed_output=None),
            Bloque(type="tool_use", id="1", name="dinero", input={}),
            Bloque(type="fallback"),
            Bloque(type="thinking", thinking="", signature="b"),
            Bloque(type="tool_use", id="2", name="dinero", input={}),
        ]

    bloques = asistente_service._bloques(Respuesta)
    assert [b["type"] for b in bloques] == ["text", "fallback", "thinking", "tool_use"]
    assert bloques[0] == {"type": "text", "text": "Veamos"}
    assert bloques[-1]["id"] == "2"
