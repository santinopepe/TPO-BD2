"""Catálogo de consultas y parámetros iniciales de los servicios del TPO."""

from copy import deepcopy

ESCRITURAS = [
    {"id": "q13", "titulo": "Administrar clientes", "descripcion": "Alta, modificación o baja lógica con evento outbox.",
     "motor": "mongo", "parametro": None, "escritura": True,
     "plantilla": {"accion": "alta", "datos": {
         "nombre": "Ana", "apellido": "Pérez", "dni": "12345678", "ciudad": "Buenos Aires",
         "provincia": "Buenos Aires", "obra_social": "Sin cobertura", "nro_afiliado": None}}},
    {"id": "q14", "titulo": "Registrar venta", "descripcion": "Registra la venta, aplica FEFO y actualiza receta y outbox.",
     "motor": "mongo", "parametro": None, "escritura": True,
     "plantilla": {"pedido": {"id_venta": "UI-V001", "id_cliente": "ID_CLIENTE",
         "id_farmaceutico": "ID_FARMACEUTICO", "medio_pago": "Efectivo",
         "items": [{"id_producto": "ID_PRODUCTO", "cantidad": 1}]}}},
    {"id": "q15", "titulo": "Completar venta pendiente", "descripcion": "Completa una venta pendiente y descuenta el stock por FEFO.",
     "motor": "mongo", "parametro": None, "escritura": True,
     "plantilla": {"id_venta": "ID_VENTA_PENDIENTE"}},
]


def catalogo(consultas):
    lecturas = [dict(id=q, titulo=t, descripcion=d, motor=m, escritura=False,
                    parametro=p if p != "reloj" else None,
                    parametros={p: ""} if p and p != "reloj" else {})
               for q, t, d, m, _, p in consultas]
    escrituras = [{**{k: v for k, v in q.items() if k != "plantilla"},
                   "parametros": deepcopy(q["plantilla"])}
                  for q in ESCRITURAS]
    return lecturas + escrituras
