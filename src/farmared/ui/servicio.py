"""Consultas y operaciones de la consola web; nunca evalúa código del usuario."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from importlib import import_module
from itertools import islice
from time import perf_counter
from threading import RLock
from pathlib import Path

from bson import json_util
from neo4j import READ_ACCESS
from neo4j.exceptions import DriverError, Neo4jError
from pymongo import timeout
from pymongo.errors import PyMongoError

from farmared.clock import SystemClock
from farmared.config import Config
from farmared.conexiones import obtener_mongo, obtener_neo4j
from farmared.errores import ErrorDominio
from farmared.ui.plantillas import catalogo

CONSULTAS = [
    ("q01", "Productos activos", "Productos y datos completos del proveedor.", "mongo", "q01_productos_activos", None),
    ("q02", "Ventas pendientes", "Ventas con farmacéutico, sucursal y total.", "mongo", "q02_ventas_pendientes", None),
    ("q03", "Historial de un cliente", "Ventas y recetas en orden cronológico.", "neo4j", "q03_historial", "id_cliente"),
    ("q04", "Clientes con varias recetas", "Clientes con más de una receta registrada.", "neo4j", "q04_clientes_con_recetas", None),
    ("q05", "Ventas por farmacéutico", "Ventas no anuladas de los últimos 60 días.", "mongo", "q05_ventas_por_farmaceutico", "reloj"),
    ("q06", "Dispensas pendientes", "Recetas prolongadas vigentes con dispensa atrasada.", "mongo", "q06_recetas_prolongadas", "reloj"),
    ("q07", "Productos más vendidos", "Los cinco productos con más unidades vendidas.", "mongo", "q07_top_productos", None),
    ("q08", "Stock bajo", "Lotes con menos de 50 unidades disponibles.", "mongo", "q08_lotes_stock_bajo", None),
    ("q09", "Ventas libres menores a $5000", "Ventas libres pendientes o completadas.", "mongo", "q09_ventas_libres", None),
    ("q10", "Clientes de una sucursal", "Clientes atendidos por profesionales de la sucursal.", "neo4j", "q10_clientes_sucursal", "id_sucursal"),
    ("q11", "Ingresos del mes", "Ingresos por farmacéutico del mes actual.", "mongo", "q11_ingresos_mensuales", None),
    ("q12", "Clientes sin ventas recientes", "Clientes sin ventas registradas en el último año.", "mongo", "q12_clientes_sin_ventas", "reloj"),
]
def invalido(mensaje):
    raise ErrorDominio("VALIDACION", mensaje)


def entero(valor, nombre, minimo, maximo):
    if type(valor) is not int or not minimo <= valor <= maximo:
        invalido(f"{nombre} debe ser un entero entre {minimo} y {maximo}.")
    return valor


def serializable(valor):
    if isinstance(valor, (datetime, date)):
        return valor.isoformat()
    if hasattr(valor, "to_native"):
        return serializable(valor.to_native())
    if isinstance(valor, dict):
        return {str(k): serializable(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple)):
        return [serializable(v) for v in valor]
    if isinstance(valor, int) and abs(valor) > 2**53 - 1:
        return {"$numberLong": str(valor)}
    if valor is None or isinstance(valor, (str, int, float, bool)):
        return valor
    if hasattr(valor, "items"):
        return {str(k): serializable(v) for k, v in valor.items()}
    import json
    return json.loads(json_util.dumps(valor))


def _validar_parametros(parametros, permitidos):
    if set(parametros) - permitidos:
        invalido("La consulta recibió parámetros no permitidos.")


class Consola:
    def __init__(self, config: Config, *, lock_path=None):
        self.config = config
        self._operaciones = RLock()
        self.lock_path = Path(lock_path) if lock_path is not None else Path.home() / ".farmared" / "sync.lock"

    def sincronizar_neo4j(self):
        from farmared.ui.sincronizacion import sincronizar_consola
        with self._operaciones:
            return sincronizar_consola(self)

    def cargar_csv(self, datos, *, importar=False):
        from farmared.ui.importacion import procesar_csv
        with self._operaciones:
            return procesar_csv(self, datos, importar=importar)

    def configuracion(self):
        return {"base": self.config.mongo_db, "consultas": catalogo(CONSULTAS), "limite": 500}

    def _mongo(self):
        return obtener_mongo(self.config)

    def estado_mongo(self):
        db = self._mongo()
        try:
            with timeout(self.config.db_timeout_ms / 1000):
                colecciones = []
                for info in db.list_collections():
                    nombre = info["name"]
                    if nombre.startswith("system."):
                        continue
                    vista = info.get("type") == "view"
                    colecciones.append({"nombre": nombre, "tipo": "vista" if vista else "colección",
                        "documentos": db[nombre].count_documents({}),
                        "indices": 0 if vista else len(db[nombre].index_information())})
                pendientes = db.outbox.count_documents({"procesado": False}) if "outbox" in {c["nombre"] for c in colecciones} else None
                return {"estado": "listo", "base": db.name,
                        "colecciones": sorted(colecciones, key=lambda c: c["nombre"]),
                        "pendientes": pendientes}
        finally:
            db.client.close()

    def _cypher(self, consulta, parametros, limite):
        with obtener_neo4j(self.config) as driver:
            with driver.session(default_access_mode=READ_ACCESS) as session:
                with session.begin_transaction(timeout=self.config.db_timeout_ms / 1000) as tx:
                    plan = tx.run("EXPLAIN " + consulta, parametros).consume()
                    if plan.query_type != "r":
                        invalido("La consola admite únicamente consultas Cypher de lectura.")
                    resultado = tx.run(consulta, parametros)
                    filas = [registro.data() for registro in islice(resultado, limite + 1)]
                    # No drenar un resultado potencialmente ilimitado.
                    return filas

    def estado_neo4j(self):
        filas = self._cypher("MATCH (n) UNWIND labels(n) AS etiqueta RETURN etiqueta, count(*) AS cantidad ORDER BY etiqueta", {}, 100)
        relaciones = self._cypher("MATCH ()-[r]->() RETURN type(r) AS tipo, count(*) AS cantidad ORDER BY tipo", {}, 100)
        return {"estado": "listo", "etiquetas": filas, "relaciones": relaciones}

    def _servicio_mongo(self, db, codigo, parametros):
        modulo = import_module(f"farmared.consultas.{codigo}")
        reloj = SystemClock()
        if codigo == "q13":
            accion = parametros["accion"]
            if accion == "alta":
                resultado = modulo.q13_alta(db, parametros.get("datos"), clock=reloj)
            elif accion == "modificar":
                resultado = modulo.q13_modificar(db, parametros.get("id_cliente"), parametros.get("datos"), clock=reloj)
            else:
                resultado = modulo.q13_baja(db, parametros.get("id_cliente"), clock=reloj)
        elif codigo == "q14":
            resultado = modulo.q14_registrar_venta(db, parametros.get("pedido"), reloj)
        else:
            resultado = modulo.q15_actualizar_stock(db, parametros.get("id_venta"), reloj)
        return {**resultado, "proyeccion": "pendiente_sync" if resultado["eventos"] else "no_comprobada"}

    def estado(self):
        def comprobar(funcion):
            try:
                return funcion()
            except ErrorDominio as error:
                return {"estado": "error", "mensaje": error.mensaje}
            except (PyMongoError, Neo4jError, DriverError):
                return {"estado": "error", "mensaje": "No se pudo leer el motor. Revisá la conexión y los permisos."}
        with ThreadPoolExecutor(max_workers=2) as pool:
            mongo = pool.submit(comprobar, self.estado_mongo)
            neo4j = pool.submit(comprobar, self.estado_neo4j)
            return {"mongo": mongo.result(), "neo4j": neo4j.result()}

    def documentos(self, nombre, pagina=0, limite=50):
        entero(pagina, "Página", 0, 100000)
        entero(limite, "Límite", 1, 500)
        db = self._mongo()
        try:
            with timeout(self.config.db_timeout_ms / 1000):
                info = next(db.list_collections(filter={"name": nombre}), None)
                if info is None or nombre.startswith("system."):
                    raise ErrorDominio("NO_EXISTE", "La colección no existe en esta base.")
                filas = list(db[nombre].find().sort("_id", 1).skip(pagina * limite).limit(limite))
                indices = [] if info.get("type") == "view" else list(db[nombre].list_indexes())
                return {"resultados": filas, "total": db[nombre].count_documents({}),
                        "indices": indices, "opciones": info.get("options", {}), "pagina": pagina}
        finally:
            db.client.close()

    def consulta(self, datos):
        with self._operaciones:
            return self._consulta(datos)

    def _consulta(self, datos):
        if not isinstance(datos, dict) or set(datos) - {"consulta", "parametros", "limite"}:
            invalido("Solo se admiten consultas del TPO con sus parámetros y límite.")
        limite = entero(datos.get("limite", 100), "Límite", 1, 500)
        parametros = datos.get("parametros", {})
        if not isinstance(parametros, dict):
            invalido("Los parámetros deben ser un objeto JSON.")
        inicio = perf_counter()
        escritura, cambios = False, None
        codigo = datos.get("consulta")
        if not isinstance(codigo, str):
            invalido("Seleccioná una consulta del TPO entre Q01 y Q15.")
        entrada = next((q for q in CONSULTAS if q[0] == codigo), None)
        if entrada is not None:
            _, _, _, motor, funcion, parametro = entrada
            _validar_parametros(parametros, {parametro} if parametro and parametro != "reloj" else set())
            args = []
            if parametro == "reloj":
                args.append(SystemClock())
            elif parametro:
                valor = parametros.get(parametro)
                if not isinstance(valor, str) or not valor.strip():
                    invalido(f"Completá {parametro}.")
                args.append(valor)
            consultar = getattr(import_module(f"farmared.consultas.{codigo}"), funcion)
            if motor == "mongo":
                db = self._mongo()
                try:
                    with timeout(self.config.db_timeout_ms / 1000):
                        filas = consultar(db, *args)
                finally:
                    db.client.close()
            else:
                with obtener_neo4j(self.config) as driver:
                    filas = consultar(driver, *args)
        elif codigo in {"q13", "q14", "q15"}:
            if codigo == "q13":
                accion = parametros.get("accion")
                if not isinstance(accion, str) or accion not in {"alta", "modificar", "baja"}:
                    invalido("Q13 admite accion: alta, modificar o baja.")
                permitidos = {
                    "alta": {"accion", "datos"},
                    "modificar": {"accion", "id_cliente", "datos"},
                    "baja": {"accion", "id_cliente"},
                }[accion]
            else:
                permitidos = {"pedido"} if codigo == "q14" else {"id_venta"}
            _validar_parametros(parametros, permitidos)
            db = self._mongo()
            try:
                with timeout(self.config.db_timeout_ms / 1000):
                    cambios = self._servicio_mongo(db, codigo, parametros)
                filas, escritura = [cambios], True
            finally:
                db.client.close()
        else:
            invalido("Consulta predefinida desconocida. Seleccioná Q01–Q15.")
        return {"resultados": filas[:limite], "cantidad": min(len(filas), limite), "escritura": escritura, "cambios": cambios,
                "truncado": len(filas) > limite, "duracion_ms": round((perf_counter() - inicio) * 1000, 1)}
