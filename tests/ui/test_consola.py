"""Contratos HTTP y límites de lectura de la consola local."""

import json
from datetime import UTC, datetime
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import MagicMock

import pytest
from bson import ObjectId

from farmared.config import Config
from farmared.errores import ErrorDominio
from farmared.ui.servidor import crear_servidor
from farmared.ui.servicio import Consola, serializable


@pytest.mark.parametrize("operacion", ["insertOne", "insertMany", "updateOne", "updateMany",
                                     "replaceOne", "deleteOne", "deleteMany", "find", "aggregate"])
def test_rechaza_operaciones_mongo_libres_antes_de_conectar(monkeypatch, operacion):
    consola = Consola(Config())
    monkeypatch.setattr(consola, "_mongo", lambda: pytest.fail("No debe conectar"))
    datos = {"coleccion": "clientes", "operacion": operacion, "filtro": {}}
    with pytest.raises(ErrorDominio, match="Solo se admiten"):
        consola.consulta({"motor": "mongo", "texto": json.dumps(datos)})


@pytest.mark.parametrize("limite", [0, 501, True, "100", -1])
def test_limite_invalido_no_conecta(monkeypatch, limite):
    consola = Consola(Config())
    monkeypatch.setattr(consola, "_mongo", lambda: pytest.fail("No debe conectar"))
    with pytest.raises(ErrorDominio):
        consola.consulta({"limite": limite})


@pytest.mark.parametrize("consulta", ["RETURN 1", "CREATE (:Cliente {id:'C1'})",
                                    "MATCH (n) SET n.activo=false", "MATCH (n) DETACH DELETE n"])
def test_rechaza_cypher_libre_antes_de_conectar(monkeypatch, consulta):
    monkeypatch.setattr("farmared.ui.servicio.obtener_neo4j", lambda _: pytest.fail("No debe conectar"))
    with pytest.raises(ErrorDominio, match="Solo se admiten"):
        Consola(Config()).consulta({"motor": "neo4j", "texto": consulta})


@pytest.mark.parametrize("solicitud", [
    {}, {"consulta": "q99"}, {"consulta": ["q01"]},
    {"consulta": "q01", "texto": "DELETE"},
    {"consulta": "q03", "parametros": {}},
    {"consulta": "q01", "parametros": {"pipeline": [{"$out": "clientes"}]}},
    {"consulta": "q13", "parametros": {"accion": "deleteMany"}},
    {"consulta": "q13", "parametros": {"accion": "baja", "id_cliente": "C1", "coleccion": "ventas"}},
    {"consulta": "q14", "parametros": {"pedido": {}, "operacion": "deleteMany"}},
])
def test_consulta_o_parametros_no_permitidos_no_conectan(monkeypatch, solicitud):
    consola = Consola(Config())
    monkeypatch.setattr(consola, "_mongo", lambda: pytest.fail("No debe conectar"))
    monkeypatch.setattr("farmared.ui.servicio.obtener_neo4j", lambda _: pytest.fail("No debe conectar"))
    with pytest.raises(ErrorDominio):
        consola.consulta(solicitud)


@pytest.mark.parametrize("codigo,parametros,funcion,argumentos", [
    ("q13", {"accion": "alta", "datos": {"nombre": "Ana"}}, "q13_alta", [{"nombre": "Ana"}]),
    ("q13", {"accion": "modificar", "id_cliente": "C1", "datos": {"email": None}},
     "q13_modificar", ["C1", {"email": None}]),
    ("q13", {"accion": "baja", "id_cliente": "C1"}, "q13_baja", ["C1"]),
    ("q14", {"pedido": {"id_venta": "V1"}}, "q14_registrar_venta", [{"id_venta": "V1"}]),
    ("q15", {"id_venta": "V1"}, "q15_actualizar_stock", ["V1"]),
])
def test_servicios_guardados_delegan_y_cierran_conexion(monkeypatch, codigo, parametros, funcion, argumentos):
    from importlib import import_module
    from farmared.clock import SystemClock

    consola = Consola(Config())
    db = MagicMock()
    reloj = SystemClock()
    resultado = {"documento": {"_id": "C1"}, "eventos": ["E1"], "reutilizada": False}
    servicio = MagicMock(return_value=resultado)
    monkeypatch.setattr(consola, "_mongo", lambda: db)
    monkeypatch.setattr("farmared.ui.servicio.SystemClock", lambda: reloj)
    monkeypatch.setattr(import_module(f"farmared.consultas.{codigo}"), funcion, servicio)
    salida = consola.consulta({"consulta": codigo, "parametros": parametros})
    if codigo == "q13":
        servicio.assert_called_once_with(db, *argumentos, clock=reloj)
    else:
        servicio.assert_called_once_with(db, *argumentos, reloj)
    assert salida["resultados"] == [{**resultado, "proyeccion": "pendiente_sync"}]
    assert salida["escritura"] and salida["cantidad"] == 1 and not salida["truncado"]
    db.client.close.assert_called_once()


def test_serializa_fechas_bson_y_valores_anidados():
    identificador = ObjectId()
    assert serializable({"id": identificador, "fecha": datetime(2026, 11, 14, tzinfo=UTC)}) == {
        "id": {"$oid": str(identificador)}, "fecha": "2026-11-14T00:00:00+00:00"}
    assert serializable(2**63 - 1) == {"$numberLong": "9223372036854775807"}


def test_un_motor_caido_no_oculta_al_otro(monkeypatch):
    consola = Consola(Config())
    def fallo():
        raise ErrorDominio("CONEXION", "MongoDB no disponible")
    monkeypatch.setattr(consola, "estado_mongo", fallo)
    monkeypatch.setattr(consola, "estado_neo4j", lambda: {"estado": "listo", "etiquetas": []})
    assert consola.estado() == {"mongo": {"estado": "error", "mensaje": "MongoDB no disponible"},
                                "neo4j": {"estado": "listo", "etiquetas": []}}


@pytest.fixture
def http():
    servidor = crear_servidor(Config(), 0)
    hilo = Thread(target=servidor.serve_forever, daemon=True)
    hilo.start()
    def pedir(ruta, *, metodo="GET", datos=None, headers=None):
        conexion = HTTPConnection("127.0.0.1", servidor.server_port, timeout=3)
        conexion.request(metodo, ruta, body=datos, headers=headers or {})
        respuesta = conexion.getresponse()
        cuerpo = respuesta.read()
        resultado = respuesta.status, dict(respuesta.getheaders()), cuerpo
        conexion.close()
        return resultado
    yield pedir
    servidor.shutdown()
    servidor.server_close()
    hilo.join(timeout=3)


def test_http_config_y_assets_sin_credenciales(http):
    status, _, cuerpo = http("/api/config")
    config = json.loads(cuerpo)
    assert status == 200
    assert len(config["consultas"]) == 15
    assert "mongo_uri" not in config and "neo4j_password" not in config
    for ruta in ("/", "/app.js", "/styles.css"):
        status, headers, cuerpo = http(ruta)
        assert status == 200 and cuerpo
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]


def test_http_consulta_json(http, monkeypatch):
    monkeypatch.setattr(Consola, "consulta", lambda self, datos: {"resultados": [{"ok": True}]})
    status, _, cuerpo = http("/api/consulta", metodo="POST", datos='{"consulta":"q01"}',
                           headers={"Content-Type": "application/json"})
    assert status == 200
    assert json.loads(cuerpo) == {"resultados": [{"ok": True}]}


@pytest.mark.parametrize("datos", [
    {"motor": "mongo", "texto": '{"coleccion":"clientes","operacion":"deleteMany","filtro":{}}'},
    {"motor": "neo4j", "texto": "MATCH (n) DETACH DELETE n"},
    {"consulta": "q01", "texto": '{"pipeline":[{"$out":"clientes"}]}'},
])
def test_http_rechaza_consultas_libres_aunque_no_se_use_la_interfaz(http, monkeypatch, datos):
    monkeypatch.setattr(Consola, "_mongo", lambda _: pytest.fail("No debe conectar"))
    monkeypatch.setattr("farmared.ui.servicio.obtener_neo4j", lambda _: pytest.fail("No debe conectar"))
    status, _, cuerpo = http("/api/consulta", metodo="POST", datos=json.dumps(datos),
                            headers={"Content-Type": "application/json"})
    assert status == 400
    assert json.loads(cuerpo)["codigo"] == "VALIDACION"


@pytest.mark.parametrize("headers", [{"Host": "evil.example"}, {"Origin": "https://evil.example"}])
def test_http_rechaza_host_y_origen_externos(http, headers):
    assert http("/api/config", headers=headers)[0] == 403


@pytest.mark.parametrize("contenido", ['[]', '{"parametros": []}', '{malformado'])
def test_http_json_invalido(http, contenido):
    assert http("/api/consulta", metodo="POST", datos=contenido,
                headers={"Content-Type": "application/json"})[0] == 400


def test_http_no_permite_traversal_ni_formularios(http):
    assert http("/../config.py")[0] == 404
    assert http("/api/consulta", metodo="POST", datos="consulta=q01",
                headers={"Content-Type": "application/x-www-form-urlencoded"})[0] == 415


def test_http_validacion_csv_y_huella_obligatoria(http):
    datos = {"origen": "proyecto", "conjunto": "originales"}
    status, _, cuerpo = http("/api/carga/validar", metodo="POST", datos=json.dumps(datos),
                            headers={"Content-Type": "application/json"})
    assert status == 200 and json.loads(cuerpo)["valido"]
    status, _, cuerpo = http("/api/carga/importar", metodo="POST", datos=json.dumps(datos),
                            headers={"Content-Type": "application/json"})
    assert status == 400 and "validación previa" in json.loads(cuerpo)["error"]


def test_http_sincronizacion_es_post_y_protege_origen(http, monkeypatch):
    monkeypatch.setattr(Consola, "sincronizar_neo4j", lambda self: {
        "estado": "sin_pendientes_observados", "procesados": 120, "pendientes_observados": 0, "fallidos": []})
    status, _, cuerpo = http("/api/sincronizar", metodo="POST", datos="{}",
                            headers={"Content-Type": "application/json"})
    assert status == 200 and json.loads(cuerpo)["procesados"] == 120
    assert http("/api/sincronizar")[0] == 404
    assert http("/api/sincronizar", metodo="POST", datos="{}",
                headers={"Content-Type": "application/json", "Origin": "https://externo.example"})[0] == 403


def test_http_csv_admite_cuerpos_mayores_que_una_consulta(http):
    import base64
    cuerpo = json.dumps({"origen": "archivos", "archivos": [{
        "nombre": "clientes.csv", "contenido_base64": base64.b64encode(b"invalido\n" * 10000).decode()}]})
    headers = {"Content-Type": "application/json"}
    assert len(cuerpo) > 65536
    status, _, resultado = http("/api/carga/validar", metodo="POST", datos=cuerpo, headers=headers)
    assert status == 200 and not json.loads(resultado)["valido"]
    assert http("/api/consulta", metodo="POST", datos=cuerpo, headers=headers)[0] == 413


def test_catalogo_sin_conexion_contiene_solo_consultas_y_parametros(monkeypatch):
    monkeypatch.setattr("farmared.ui.servicio.obtener_mongo", lambda _: pytest.fail("No debe conectar"))
    catalogo = Consola(Config()).configuracion()["consultas"]
    assert {q["id"] for q in catalogo} == {f"q{i:02}" for i in range(1, 16)}
    assert len(catalogo) == 15
    assert all("texto" not in q for q in catalogo)
    q03 = next(q for q in catalogo if q["id"] == "q03")
    assert q03["parametro"] == "id_cliente" and q03["parametros"] == {"id_cliente": ""}
    assert all(q["escritura"] == (q["id"] in {"q13", "q14", "q15"}) for q in catalogo)
    q13 = next(q for q in catalogo if q["id"] == "q13")
    assert q13["parametros"]["accion"] == "alta" and "operacion" not in q13["parametros"]
    q13["parametros"]["datos"]["nombre"] = "Modificado"
    nuevo = Consola(Config()).configuracion()["consultas"]
    assert next(q for q in nuevo if q["id"] == "q13")["parametros"]["datos"]["nombre"] == "Ana"
