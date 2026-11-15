"""Integración del esquema sobre MongoDB real; cada prueba usa su propia base."""

import os
import json
import subprocess
import sys
from dataclasses import replace
from uuid import uuid4

import pytest

from farmared.config import Config
from farmared.conexiones import obtener_mongo
from farmared.errores import ErrorDominio
from farmared.esquema.base_mongo import VALIDADORES, preparar_mongo_base

pytestmark = pytest.mark.skipif(
    not any(os.environ.get(k) == "1" for k in ("FARMARED_TEST_MONGO", "FARMARED_TEST_INTEGRACION")),
    reason="Activar FARMARED_TEST_MONGO=1 con MongoDB replica set de prueba.",
)


@pytest.fixture
def db():
    nombre = f"farmared_test_a_esquema_{uuid4().hex}"
    database = obtener_mongo(replace(Config.from_env(), mongo_db=nombre))
    try:
        yield database
    finally:
        database.client.drop_database(nombre)
        database.client.close()


def _catalogo(db):
    return {
        info["name"]: {"options": info.get("options", {}), "indices": db[info["name"]].index_information()}
        for info in db.list_collections()
    }


def test_preflight_rechaza_datos_invalidos_antes_de_crear_otras_colecciones(db):
    db.productos.insert_one({"_id": "A-INVALIDO", "precio_unit": 2.0})
    antes = _catalogo(db)
    with pytest.raises(ErrorDominio, match="documentos que incumplen"):
        preparar_mongo_base(db)
    assert _catalogo(db) == antes
    assert db.productos.find_one()["precio_unit"] == 2.0


@pytest.mark.parametrize("situacion", ["validador", "indice", "vista"])
def test_no_reemplaza_definiciones_incompatibles(db, situacion):
    if situacion == "validador":
        db.create_collection("clientes", validator={"dni": {"$type": "string"}})
    elif situacion == "indice":
        db.clientes.create_index("dni", name="uq_clientes_dni", unique=False)
    else:
        db.create_collection("fuente_vista")
        db.command("create", "clientes", viewOn="fuente_vista", pipeline=[])
    antes = {info["name"]: info.get("options", {}) for info in db.list_collections()}
    with pytest.raises(ErrorDominio):
        preparar_mongo_base(db)
    assert {info["name"]: info.get("options", {}) for info in db.list_collections()} == antes


def test_cli_real_sin_neo4j_e_informa_conflicto_sin_exito(db):
    env = os.environ.copy()
    env["NEO4J_PASSWORD"] = ""
    comando = [sys.executable, "-m", "farmared", "preparar-mongo", "--base", db.name]
    resultado = subprocess.run(comando, env=env, capture_output=True, text=True)
    assert resultado.returncode == 0, resultado.stderr
    assert json.loads(resultado.stdout)["base"] == db.name
    assert json.loads(resultado.stdout)["esquema"] == "listo"
    assert all(db[n].count_documents({}) == 0 for n in VALIDADORES)
    # Simula datos heredados que el motor recibió con bypass administrativo.
    db.productos.insert_one({"_id": "A-LEGADO-INVALIDO"}, bypass_document_validation=True)
    resultado = subprocess.run(comando, env=env, capture_output=True, text=True)
    assert resultado.returncode == 1
    assert resultado.stdout == ""
    assert "INTEGRIDAD" in resultado.stderr
    assert db.productos.count_documents({}) == 1
