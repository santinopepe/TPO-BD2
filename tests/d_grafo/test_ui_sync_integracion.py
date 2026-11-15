"""El flujo CSV + Neo4j usa los contenedores exclusivos de los tests de D."""

import os
from contextlib import nullcontext
from dataclasses import replace
from uuid import uuid4

import pytest

from farmared.conexiones import obtener_mongo
from farmared.errores import ErrorDominio
from farmared.proyeccion.verificacion import verificar_proyeccion
from farmared.ui.servicio import Consola

pytestmark = pytest.mark.skipif(os.getenv("FARMARED_TEST_UI_SYNC") != "1",
                              reason="Activar FARMARED_TEST_UI_SYNC=1 con Docker disponible.")


def test_importacion_fallo_neo_retry_y_repeticion_sin_duplicados(driver, mongo_config, monkeypatch, tmp_path):
    from farmared.ui import sincronizacion as modulo
    config = replace(mongo_config, mongo_db="farmared_test_ui_sync_" + uuid4().hex)
    consola = Consola(config, lock_path=tmp_path / "sync.lock")
    db = obtener_mongo(config)
    class Prestado:
        def __enter__(self): return driver
        def __exit__(self, *_): pass
    def caido(_):
        raise ErrorDominio("CONEXION", "Neo4j apagado para la prueba")
    try:
        fuente = {"origen": "proyecto", "conjunto": "completo"}
        previo = consola.cargar_csv(fuente)
        solicitud = {**fuente, "huella_esperada": previo["huella"]}
        monkeypatch.setattr(modulo, "obtener_neo4j", caido)
        parcial = consola.cargar_csv(solicitud, importar=True)
        assert parcial["carga"]["carga"] == "completa"
        assert parcial["sincronizacion"]["estado"] == "error"
        assert db.outbox.count_documents({"procesado": False}) == 120
        monkeypatch.setattr(modulo, "obtener_neo4j", lambda _: Prestado())
        # Repetir la carga dispara automáticamente la sincronización pendiente.
        recuperada = consola.cargar_csv(solicitud, importar=True)
        assert recuperada["carga"]["reutilizada"]
        assert recuperada["sincronizacion"]["procesados"] == 120
        assert recuperada["sincronizacion"]["pendientes_observados"] == 0
        informe = verificar_proyeccion(db, driver, consola.lock_path, confirmar_escrituras_pausadas=True)
        assert informe["equivalente"]
        assert consola.sincronizar_neo4j()["procesados"] == 0
        assert consola.cargar_csv(solicitud, importar=True)["sincronizacion"]["procesados"] == 0
        assert db.outbox.count_documents({}) == 120
        assert db.ventas.count_documents({}) == 28
    finally:
        db.client.drop_database(config.mongo_db)
        db.client.close()


def test_quince_consultas_guardadas_y_rechazo_de_operaciones_libres(driver, mongo_config, monkeypatch, tmp_path):
    from farmared.ui import servicio, sincronizacion

    config = replace(mongo_config, mongo_db="farmared_test_ui_consultas_" + uuid4().hex, db_timeout_ms=10000)
    consola = Consola(config, lock_path=tmp_path / "sync.lock")
    db = obtener_mongo(config)
    monkeypatch.setattr(servicio, "obtener_neo4j", lambda _: nullcontext(driver))
    monkeypatch.setattr(sincronizacion, "obtener_neo4j", lambda _: nullcontext(driver))
    try:
        fuente = {"origen": "proyecto", "conjunto": "completo"}
        previo = consola.cargar_csv(fuente)
        carga = consola.cargar_csv({**fuente, "huella_esperada": previo["huella"]}, importar=True)
        assert carga["sincronizacion"]["fallidos"] == []
        for numero in range(1, 13):
            codigo = f"q{numero:02}"
            parametros = {"id_cliente": "C001"} if codigo == "q03" else {"id_sucursal": "S001"} if codigo == "q10" else {}
            resultado = consola.consulta({"consulta": codigo, "parametros": parametros, "limite": 500})
            assert not resultado["escritura"] and not resultado["truncado"]
            assert resultado["cantidad"] == len(resultado["resultados"])
            if codigo == "q01":
                assert resultado["cantidad"] == 20
            elif codigo == "q02":
                assert resultado["cantidad"] == 5
        documentos = consola.documentos("productos", pagina=0, limite=2)
        assert documentos["total"] == 23 and len(documentos["resultados"]) == 2
        catalogo = consola.configuracion()["consultas"]
        parametros = next(q for q in catalogo if q["id"] == "q13")["parametros"]
        parametros["datos"]["dni"] = "98151513"
        alta = consola.consulta({"consulta": "q13", "parametros": parametros})["cambios"]
        id_cliente = alta["documento"]["_id"]
        assert alta["documento"]["activo"] and len(alta["eventos"]) == 1
        modificacion = consola.consulta({"consulta": "q13", "parametros": {
            "accion": "modificar", "id_cliente": id_cliente, "datos": {"email": "ui@example.test"},
        }})["cambios"]
        assert modificacion["documento"]["email"] == "ui@example.test"
        pedido = {"id_venta": "UI-V-" + uuid4().hex, "id_cliente": id_cliente,
                  "id_farmaceutico": "A-F001", "medio_pago": "Efectivo",
                  "items": [{"id_producto": "A-PRD001", "cantidad": 1}]}
        venta = consola.consulta({"consulta": "q14", "parametros": {"pedido": pedido}})["cambios"]
        assert venta["documento"]["estado"] == "Completada" and venta["documento"]["total"] == 4999
        assert db.stock_lotes.find_one({"_id": "A-L006"})["unidades"] == 48
        pendiente = consola.consulta({"consulta": "q15", "parametros": {"id_venta": "V011"}})["cambios"]
        assert pendiente["documento"]["estado"] == "Completada"
        assert db.stock_lotes.find_one({"_id": "L014"})["unidades"] == 44
        baja = consola.consulta({"consulta": "q13", "parametros": {"accion": "baja", "id_cliente": id_cliente}})["cambios"]
        assert baja["documento"]["activo"] is False
        assert db.clientes.find_one({"_id": id_cliente}) is not None
        assert db.ventas.find_one({"_id": pedido["id_venta"]}) is not None
        sincronizada = consola.sincronizar_neo4j()
        assert sincronizada["procesados"] == 5 and sincronizada["fallidos"] == []
        antes = {c: list(db[c].find().sort("_id", 1)) for c in previo["conteos_documentos"]}
        eventos = list(db.outbox.find().sort("_id", 1))
        solicitudes = [
            {"motor": "mongo", "texto": '{"coleccion":"clientes","operacion":"deleteMany","filtro":{}}'},
            {"motor": "neo4j", "texto": "MATCH (n) DETACH DELETE n"},
            {"consulta": "q01", "parametros": {"pipeline": [{"$out": "clientes"}]}},
        ]
        for solicitud in solicitudes:
            with pytest.raises(ErrorDominio) as error:
                consola.consulta(solicitud)
            assert error.value.codigo == "VALIDACION"
        assert {c: list(db[c].find().sort("_id", 1)) for c in antes} == antes
        assert list(db.outbox.find().sort("_id", 1)) == eventos
        assert verificar_proyeccion(db, driver, consola.lock_path, confirmar_escrituras_pausadas=True)["equivalente"]
        assert consola.estado()["mongo"]["estado"] == "listo"
        assert consola.estado()["neo4j"]["estado"] == "listo"
    finally:
        db.client.drop_database(config.mongo_db)
        db.client.close()
