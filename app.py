from io import BytesIO

import qrcode
from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from pymongo import MongoClient
from pymongo.errors import CollectionInvalid, PyMongoError
from bson import ObjectId
from datetime import datetime, timedelta, timezone
import os
from threading import Lock
import uuid
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)

mongo_uri = os.environ.get("MONGO_URI")
if not mongo_uri:
    if os.environ.get("RENDER"):
        raise RuntimeError("Configura MONGO_URI en Render.")
    mongo_uri = "mongodb://127.0.0.1:27017/"

cliente = MongoClient(
    mongo_uri,
    serverSelectionTimeoutMS=10000,
    tz_aware=True,
)
base_datos = cliente["base_tech"]
alumnos = base_datos["productos"]
reservas = base_datos["reservas"]
pedidos = base_datos["pedidos"]
DURACION_RESERVA_MINUTOS = 5

_inicializacion_lock = Lock()
_base_datos_inicializada = False


def consolidar_reservas_repetidas():
    grupos = reservas.aggregate([
        {"$match": {"estado": "activa"}},
        {
            "$group": {
                "_id": {
                    "reserva_id": "$reserva_id",
                    "producto_id": "$producto_id",
                },
                "ids": {"$push": "$_id"},
            }
        },
        {"$match": {"$expr": {"$gt": [{"$size": "$ids"}, 1]}}},
    ])
    for grupo in grupos:
        ids = grupo["ids"]

        def consolidar(sesion):
            repetidas = list(
                reservas.find(
                    {"_id": {"$in": ids}, "estado": "activa"},
                    session=sesion,
                )
            )
            if len(repetidas) < 2:
                return
            conservar = repetidas[0]
            reservas.update_one(
                {"_id": conservar["_id"]},
                {
                    "$set": {
                        "cantidad": sum(item["cantidad"] for item in repetidas),
                        "creada_en": min(item["creada_en"] for item in repetidas),
                        "vence_en": max(item["vence_en"] for item in repetidas),
                    }
                },
                session=sesion,
            )
            reservas.delete_many(
                {"_id": {"$in": [item["_id"] for item in repetidas[1:]]}},
                session=sesion,
            )

        with cliente.start_session() as sesion:
            sesion.with_transaction(consolidar)


def inicializar_base_datos():
    global _base_datos_inicializada
    if _base_datos_inicializada:
        return
    with _inicializacion_lock:
        if _base_datos_inicializada:
            return
        nombres_colecciones = base_datos.list_collection_names()
        for nombre in ("reservas", "pedidos"):
            if nombre not in nombres_colecciones:
                try:
                    base_datos.create_collection(nombre)
                except CollectionInvalid:
                    if nombre not in base_datos.list_collection_names():
                        raise
        consolidar_reservas_repetidas()
        reservas.create_index(
            [("reserva_id", 1), ("producto_id", 1)],
            unique=True,
        )
        reservas.create_index([("estado", 1), ("vence_en", 1)])
        reservas.create_index([("reserva_id", 1), ("estado", 1)])
        reservas.create_index("vence_en")
        pedidos.create_index("reserva_id")
        alumnos.update_many(
            {"existencias": {"$exists": False}},
            {"$set": {"existencias": 0, "reservadas": 0}},
        )
        alumnos.update_many(
            {"existencias": None},
            {"$set": {"existencias": 0, "reservadas": 0}},
        )
        alumnos.update_many(
            {"reservadas": None},
            {"$set": {"reservadas": 0}},
        )
        _base_datos_inicializada = True


def ahora_utc():
    return datetime.now(timezone.utc)


def ejecutar_transaccion(operacion):
    with cliente.start_session() as sesion:
        return sesion.with_transaction(operacion)


def liberar_reservas_vencidas():
    vencidas = list(
        reservas.find({
            "estado": "activa",
            "vence_en": {"$lte": ahora_utc()},
        })
    )
    for reserva in vencidas:
        def liberar(sesion):
            actual = reservas.find_one(
                {
                    "_id": reserva["_id"],
                    "estado": "activa",
                    "vence_en": {"$lte": ahora_utc()},
                },
                session=sesion,
            )
            if actual is None:
                return
            resultado = alumnos.update_one(
                {
                    "_id": actual["producto_id"],
                    "reservadas": {"$gte": actual["cantidad"]},
                },
                {"$inc": {"reservadas": -actual["cantidad"]}},
                session=sesion,
            )
            if resultado.modified_count != 1:
                raise RuntimeError(
                    "No se pudo liberar el inventario de una reserva vencida."
                )
            reservas.delete_one(
                {"_id": actual["_id"], "estado": "activa"},
                session=sesion,
            )

        ejecutar_transaccion(liberar)


@app.before_request
def limpiar_reservas_vencidas():
    endpoints_con_base_datos = {
        "inicio",
        "ver_carrito",
        "ficha_producto",
        "codigo_qr",
        "agregar",
        "editar",
        "eliminar",
        "api_reserva_visitante",
        "api_reservas",
        "api_cancelar_reserva",
        "api_confirmar_reserva",
        "api_productos",
        "api_producto",
    }
    if request.endpoint not in endpoints_con_base_datos:
        return
    inicializar_base_datos()
    if (
        request.path == "/"
        or request.path == "/carrito"
        or request.path.startswith("/api/reservas")
        or request.path.startswith("/api/productos")
    ):
        liberar_reservas_vencidas()


def obtener_reserva_id():
    reserva_id = request.headers.get("X-Reserva-Id", "")
    if len(reserva_id) != 32 or any(
        caracter not in "0123456789abcdef" for caracter in reserva_id
    ):
        abort(400, description="El folio de visitante no es válido.")
    return reserva_id


def leer_cantidad(datos):
    cantidad = datos.get("cantidad") if isinstance(datos, dict) else None
    if isinstance(cantidad, bool):
        abort(400, description="La cantidad debe ser un entero positivo.")
    if isinstance(cantidad, str):
        cantidad = cantidad.strip()
        if not cantidad.isdecimal():
            abort(400, description="La cantidad debe ser un entero positivo.")
        cantidad = int(cantidad)
    if not isinstance(cantidad, int) or cantidad < 1:
        abort(400, description="La cantidad debe ser un entero positivo.")
    return cantidad


def buscar_reserva_id(id):
    if not ObjectId.is_valid(id):
        abort(404, description="La reserva no existe o ya no está activa.")
    reserva = reservas.find_one({
        "_id": ObjectId(id),
        "reserva_id": obtener_reserva_id(),
        "estado": "activa",
        "vence_en": {"$gt": ahora_utc()},
    })
    if reserva is None:
        abort(404, description="La reserva no existe o ya no está activa.")
    return reserva


def reserva_json(reserva):
    producto = alumnos.find_one({"_id": reserva["producto_id"]})
    return {
        "id": str(reserva["_id"]),
        "reserva_id": reserva["reserva_id"],
        "producto_id": str(reserva["producto_id"]),
        "producto": producto["nombre"] if producto else "Producto",
        "cantidad": reserva["cantidad"],
        "estado": reserva["estado"],
        "creada_en": reserva["creada_en"].isoformat(),
        "vence_en": reserva["vence_en"].isoformat(),
    }


def leer_formulario(datos=None, existencias_actuales=0):
    if datos is None:
        datos = request.form
    campos = ("nombre", "categoria", "estado")
    if any(not isinstance(datos.get(c, ""), str) for c in campos):
        abort(400, description="Los campos deben contener texto.")
    nombre = datos.get("nombre", "").strip()
    categoria = datos.get("categoria", "").strip()
    estado = datos.get("estado", "").strip()
    if not nombre or not categoria or not estado:
        abort(400, description="Completa nombre, categoría y estado.")
    if len(nombre) > 80 or len(categoria) > 20:
        abort(400, description="Máximo: nombre 80 y categoría 20.")
    if estado not in ["Disponible", "Agotado"]:
        abort(400, description="Selecciona un estado válido.")
    existencias = datos.get("existencias", existencias_actuales)
    if isinstance(existencias, str):
        existencias = existencias.strip()
        if not existencias.isdecimal():
            abort(400, description="Las existencias deben ser un entero no negativo.")
        existencias = int(existencias)
    elif isinstance(existencias, bool) or not isinstance(existencias, int):
        abort(400, description="Las existencias deben ser un entero no negativo.")
    if existencias < 0:
        abort(400, description="Las existencias deben ser un entero no negativo.")
    return {
        "nombre": nombre,
        "categoria": categoria,
        "estado": estado,
        "existencias": existencias,
    }


def validar_existencias_reservadas(datos, alumno):
    if datos["existencias"] < alumno.get("reservadas", 0):
        abort(
            400,
            description=(
                "Las existencias no pueden ser menores que las unidades reservadas."
            ),
        )

def buscar_alumno(id):
    if not ObjectId.is_valid(id):
        abort(404, description="La clave del producto no es válida.")
    alumno = alumnos.find_one({"_id": ObjectId(id)})
    if alumno is None:
        abort(404, description="Este producto ya no existe.")
    return alumno

@app.route("/")
def inicio():
    lista = list(alumnos.find().sort("nombre", 1))
    for producto in lista:
        producto["disponibles"] = max(
            0,
            int(producto.get("existencias", 0))
            - int(producto.get("reservadas", 0)),
        )
    return render_template("index.html", alumnos=lista)


@app.route("/carrito")
def ver_carrito():
    return render_template("carrito.html")


@app.route("/producto/<id>")
def ficha_producto(id):
    producto = buscar_alumno(id)
    producto["disponibles"] = max(
        0,
        int(producto.get("existencias", 0))
        - int(producto.get("reservadas", 0)),
    )
    return render_template("producto.html", producto=producto)


def enlace_ficha_producto(id):
    ruta = url_for("ficha_producto", id=id)
    base_url = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if base_url:
        return f"{base_url}{ruta}"
    return url_for("ficha_producto", id=id, _external=True)


@app.route("/producto/<id>/qr.png")
def codigo_qr(id):
    buscar_alumno(id)
    imagen = qrcode.make(enlace_ficha_producto(id))
    archivo = BytesIO()
    imagen.save(archivo, format="PNG")
    archivo.seek(0)
    return send_file(archivo, mimetype="image/png")


@app.route("/agregar", methods=["POST"])
def agregar():
    datos = leer_formulario()
    datos["reservadas"] = 0
    alumnos.insert_one(datos)
    return redirect(url_for("inicio"))

@app.route("/editar/<id>", methods=["GET", "POST"])
def editar(id):
    alumno = buscar_alumno(id)
    if request.method == "POST":
        datos = leer_formulario(
            existencias_actuales=alumno.get("existencias", 0)
        )
        validar_existencias_reservadas(datos, alumno)
        resultado = alumnos.update_one(
            {
                "_id": alumno["_id"],
                "$expr": {"$gte": [datos["existencias"], "$reservadas"]},
            },
            {"$set": datos},
        )
        if resultado.matched_count != 1:
            abort(
                409,
                description=(
                    "Las existencias cambiaron y no pueden quedar por debajo "
                    "de las unidades reservadas."
                ),
            )
        return redirect(url_for("inicio"))
    return render_template("editar.html", alumno=alumno)

@app.route("/eliminar/<id>", methods=["POST"])
def eliminar(id):
    alumno = buscar_alumno(id)
    if alumno.get("reservadas", 0):
        abort(
            400,
            description="No se puede eliminar un producto con unidades reservadas.",
        )
    resultado = alumnos.delete_one({
        "_id": alumno["_id"],
        "reservadas": 0,
    })
    if resultado.deleted_count != 1:
        abort(
            409,
            description="No se puede eliminar un producto con unidades reservadas.",
        )
    return redirect(url_for("inicio"))

@app.errorhandler(PyMongoError)
def error_mongo(error):
    mensaje = "No fue posible conectar con la base de datos."
    if request.path.startswith("/api/"):
        return jsonify({"error": mensaje}), 503
    return render_template("error.html", mensaje=mensaje), 503

@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(409)
def error_peticion(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": error.description}), error.code
    return render_template(
        "error.html", mensaje=error.description
    ), error.code


@app.route("/api/reservas/visitante", methods=["POST"])
def api_reserva_visitante():
    return jsonify({"reserva_id": uuid.uuid4().hex}), 201


@app.route("/api/reservas", methods=["GET", "POST"])
def api_reservas():
    reserva_id = obtener_reserva_id()
    if request.method == "GET":
        lista = reservas.find({
            "reserva_id": reserva_id,
            "estado": "activa",
            "vence_en": {"$gt": ahora_utc()},
        }).sort("creada_en", 1)
        return jsonify([reserva_json(reserva) for reserva in lista])

    datos = request.get_json(silent=True)
    if not isinstance(datos, dict):
        abort(400, description="Envía un objeto JSON válido.")
    cantidad = leer_cantidad(datos)
    producto_id = datos.get("producto_id")
    if not isinstance(producto_id, str) or not ObjectId.is_valid(producto_id):
        abort(400, description="La clave del producto no es válida.")
    producto_object_id = ObjectId(producto_id)
    ahora = ahora_utc()
    filtro_reserva = {
        "reserva_id": reserva_id,
        "producto_id": producto_object_id,
    }
    nueva_reserva_id = ObjectId()
    vence_en = ahora + timedelta(minutes=DURACION_RESERVA_MINUTOS)

    def reservar(sesion):
        resultado = alumnos.update_one(
            {
                "_id": producto_object_id,
                "estado": "Disponible",
                "$expr": {
                    "$gte": [
                        {"$subtract": ["$existencias", "$reservadas"]},
                        cantidad,
                    ]
                },
            },
            {"$inc": {"reservadas": cantidad}},
            session=sesion,
        )
        if resultado.modified_count != 1:
            return None
        reservas.update_one(
            filtro_reserva,
            {
                "$inc": {"cantidad": cantidad},
                "$set": {"estado": "activa", "vence_en": vence_en},
                "$setOnInsert": {
                    "_id": nueva_reserva_id,
                    "creada_en": ahora,
                },
            },
            upsert=True,
            session=sesion,
        )
        return reservas.find_one(filtro_reserva, session=sesion)

    reserva = ejecutar_transaccion(reservar)
    if reserva is None:
        if alumnos.find_one({"_id": producto_object_id}) is None:
            abort(404, description="Este producto ya no existe.")
        abort(
            409,
            description=(
                "El producto no está disponible o no hay suficientes unidades."
            ),
        )
    return jsonify(reserva_json(reserva)), 201


@app.route("/api/reservas/<id>/cancelar", methods=["POST"])
def api_cancelar_reserva(id):
    reserva = buscar_reserva_id(id)

    def cancelar(sesion):
        actual = reservas.find_one(
            {
                "_id": reserva["_id"],
                "reserva_id": reserva["reserva_id"],
                "estado": "activa",
                "vence_en": {"$gt": ahora_utc()},
            },
            session=sesion,
        )
        if actual is None:
            return False
        resultado = alumnos.update_one(
            {
                "_id": actual["producto_id"],
                "reservadas": {"$gte": actual["cantidad"]},
            },
            {"$inc": {"reservadas": -actual["cantidad"]}},
            session=sesion,
        )
        if resultado.modified_count != 1:
            raise RuntimeError("No se pudo liberar el inventario de la reserva.")
        reservas.delete_one(
            {"_id": actual["_id"], "estado": "activa"},
            session=sesion,
        )
        return True

    if not ejecutar_transaccion(cancelar):
        abort(404, description="La reserva ya no está activa.")
    return "", 204


@app.route("/api/reservas/<id>/confirmar", methods=["POST"])
def api_confirmar_reserva(id):
    reserva = buscar_reserva_id(id)
    producto_nombre = reserva_json(reserva)["producto"]
    pedido_id = ObjectId()
    creado_en = ahora_utc()

    def confirmar(sesion):
        actual = reservas.find_one(
            {
                "_id": reserva["_id"],
                "reserva_id": reserva["reserva_id"],
                "estado": "activa",
                "vence_en": {"$gt": ahora_utc()},
            },
            session=sesion,
        )
        if actual is None:
            return False
        producto = alumnos.find_one(
            {"_id": actual["producto_id"]},
            session=sesion,
        )
        if producto is None:
            return False
        resultado = alumnos.update_one(
            {
                "_id": actual["producto_id"],
                "existencias": {"$gte": actual["cantidad"]},
                "reservadas": {"$gte": actual["cantidad"]},
            },
            {
                "$inc": {
                    "existencias": -actual["cantidad"],
                    "reservadas": -actual["cantidad"],
                }
            },
            session=sesion,
        )
        if resultado.modified_count != 1:
            return False
        pedidos.insert_one(
            {
                "_id": pedido_id,
                "reserva_id": actual["reserva_id"],
                "producto_id": actual["producto_id"],
                "producto": producto["nombre"],
                "cantidad": actual["cantidad"],
                "estado": "confirmado",
                "creada_en": creado_en,
            },
            session=sesion,
        )
        reservas.delete_one(
            {"_id": actual["_id"], "estado": "activa"},
            session=sesion,
        )
        return True

    if not ejecutar_transaccion(confirmar):
        abort(409, description="La reserva venció o ya no se puede confirmar.")
    return jsonify({
        "pedido_id": str(pedido_id),
        "producto": producto_nombre,
        "cantidad": reserva["cantidad"],
        "estado": "confirmado",
    }), 201


@app.route("/ayuda")
def ayuda():
    fecha = datetime.now().strftime("%d/%m/%Y")
    return render_template("ayuda.html", fecha=fecha)


def producto_json(producto):
    existencias = producto.get("existencias", 0)
    reservadas = producto.get("reservadas", 0)
    return {
        "id": str(producto["_id"]),
        "nombre": producto["nombre"],
        "categoria": producto["categoria"],
        "estado": producto["estado"],
        "existencias": existencias,
        "reservadas": reservadas,
        "disponibles": max(0, existencias - reservadas),
    }


def leer_json(existencias_actuales=0):
    datos = request.get_json(silent=True)
    if not isinstance(datos, dict):
        abort(400, description="Envía un objeto JSON válido.")
    return leer_formulario(datos, existencias_actuales)


@app.route("/api/productos", methods=["GET", "POST"])
def api_productos():
    if request.method == "POST":
        datos = leer_json()
        datos["reservadas"] = 0
        resultado = alumnos.insert_one(datos)
        producto = buscar_alumno(str(resultado.inserted_id))
        return jsonify(producto_json(producto)), 201
    lista = alumnos.find().sort("nombre", 1)
    return jsonify([producto_json(p) for p in lista])


@app.route("/api/productos/<id>", methods=["GET", "PUT", "DELETE"])
def api_producto(id):
    producto = buscar_alumno(id)
    if request.method == "PUT":
        datos = leer_json(producto.get("existencias", 0))
        validar_existencias_reservadas(datos, producto)
        resultado = alumnos.update_one(
            {
                "_id": producto["_id"],
                "$expr": {"$gte": [datos["existencias"], "$reservadas"]},
            },
            {"$set": datos},
        )
        if resultado.matched_count != 1:
            abort(
                409,
                description=(
                    "Las existencias cambiaron y no pueden quedar por debajo "
                    "de las unidades reservadas."
                ),
            )
        return jsonify(producto_json(buscar_alumno(id)))
    if request.method == "DELETE":
        resultado = alumnos.delete_one({
            "_id": producto["_id"],
            "reservadas": 0,
        })
        if resultado.deleted_count != 1:
            abort(
                409,
                description="No se puede eliminar un producto con unidades reservadas.",
            )
        return "", 204
    return jsonify(producto_json(producto))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
