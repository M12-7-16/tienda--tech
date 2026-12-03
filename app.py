import base64
import json
from io import BytesIO
from decimal import Decimal, InvalidOperation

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
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request as HttpRequest, urlopen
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
MONEDA_PAGO = "MXN"
MAX_PRECIO_CENTAVOS = 9_999_999_999


class PayPalError(Exception):
    pass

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
        pedidos.create_index("paypal_order_id", unique=True, sparse=True)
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
            pago = pedidos.find_one(
                {
                    "_id": actual.get("pago_pedido_id"),
                    "estado": "capturando",
                },
                session=sesion,
            ) if actual.get("pago_pedido_id") else None
            if pago:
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
            pedidos.update_many(
                {
                    "reserva_object_id": actual["_id"],
                    "estado": {"$in": ["creando", "pendiente", "capturando"]},
                },
                {"$set": {"estado": "expirado"}},
                session=sesion,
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
        "api_pagar_reserva",
        "api_estado_pago_paypal",
        "codigo_qr_pago_paypal",
        "retorno_pago_paypal",
        "cancelar_pago_paypal",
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
        or request.endpoint in {"retorno_pago_paypal", "cancelar_pago_paypal"}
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
    precio_centavos = obtener_precio_centavos(producto) if producto else 0
    return {
        "id": str(reserva["_id"]),
        "reserva_id": reserva["reserva_id"],
        "producto_id": str(reserva["producto_id"]),
        "producto": producto["nombre"] if producto else "Producto",
        "cantidad": reserva["cantidad"],
        "precio_unitario": formatear_precio(precio_centavos),
        "total": formatear_precio(precio_centavos * reserva["cantidad"]),
        "moneda": MONEDA_PAGO,
        "pago_pedido_id": (
            str(reserva["pago_pedido_id"])
            if reserva.get("pago_pedido_id")
            else None
        ),
        "pago_estado": reserva.get("_pago_estado"),
        "estado": reserva["estado"],
        "creada_en": reserva["creada_en"].isoformat(),
        "vence_en": reserva["vence_en"].isoformat(),
    }


def formatear_precio(centavos):
    return f"{centavos // 100}.{centavos % 100:02d}"


def precio_a_centavos(valor):
    if isinstance(valor, bool) or valor is None:
        raise ValueError("Ingresa un precio válido.")
    try:
        importe = Decimal(str(valor).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("Ingresa un precio válido.") from None
    if not importe.is_finite() or importe < 0:
        raise ValueError("El precio debe ser un importe no negativo.")
    centavos = importe * 100
    if centavos != centavos.to_integral_value():
        raise ValueError("El precio debe tener como máximo dos decimales.")
    centavos = int(centavos)
    if centavos > MAX_PRECIO_CENTAVOS:
        raise ValueError("El precio excede el máximo permitido.")
    return centavos


def obtener_precio_centavos(producto):
    if "precio_centavos" in producto:
        precio = producto["precio_centavos"]
        if isinstance(precio, bool) or not isinstance(precio, int) or precio < 0:
            raise RuntimeError("El precio almacenado del producto no es válido.")
        return precio
    precio_anterior = producto.get("precio")
    if precio_anterior is None:
        return 0
    return precio_a_centavos(precio_anterior)


def leer_formulario(
    datos=None,
    existencias_actuales=0,
    precio_actual_centavos=0,
):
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
    try:
        precio_centavos = precio_a_centavos(
            datos.get("precio", formatear_precio(precio_actual_centavos))
        )
    except ValueError as error:
        abort(400, description=str(error))
    return {
        "nombre": nombre,
        "categoria": categoria,
        "estado": estado,
        "existencias": existencias,
        "precio_centavos": precio_centavos,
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
        producto["precio"] = formatear_precio(
            obtener_precio_centavos(producto)
        )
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
    producto["precio"] = formatear_precio(
        obtener_precio_centavos(producto)
    )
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


def url_publica(endpoint, **valores):
    ruta = url_for(endpoint, **valores)
    base_url = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if base_url:
        return f"{base_url}{ruta}"
    return url_for(endpoint, _external=True, **valores)


def paypal_configuracion():
    client_id = os.environ.get("PAYPAL_CLIENT_ID", "").strip()
    client_secret = os.environ.get("PAYPAL_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise PayPalError(
            "Configura PAYPAL_CLIENT_ID y PAYPAL_CLIENT_SECRET para aceptar pagos."
        )
    entorno = os.environ.get("PAYPAL_ENV", "sandbox").strip().lower()
    urls = {
        "sandbox": "https://api-m.sandbox.paypal.com",
        "live": "https://api-m.paypal.com",
    }
    if entorno not in urls:
        raise PayPalError("PAYPAL_ENV debe ser sandbox o live.")
    return client_id, client_secret, urls[entorno]


def paypal_json_request(peticion):
    try:
        with urlopen(peticion, timeout=15) as respuesta:
            datos = json.loads(respuesta.read().decode("utf-8"))
            if not isinstance(datos, dict):
                raise PayPalError("PayPal devolvió una respuesta inválida.")
            return datos
    except HTTPError as error:
        app.logger.warning("PayPal returned HTTP %s.", error.code)
        raise PayPalError(
            "PayPal no pudo completar la operación. Inténtalo nuevamente."
        ) from None
    except (URLError, TimeoutError, OSError):
        app.logger.warning("PayPal could not be reached.")
        raise PayPalError(
            "No fue posible conectar con PayPal. Inténtalo nuevamente."
        ) from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        app.logger.warning("PayPal returned an invalid response.")
        raise PayPalError(
            "PayPal devolvió una respuesta inválida. Inténtalo nuevamente."
        ) from None


def paypal_access_token():
    client_id, client_secret, api_base = paypal_configuracion()
    credenciales = base64.b64encode(
        f"{client_id}:{client_secret}".encode("utf-8")
    ).decode("ascii")
    peticion = HttpRequest(
        f"{api_base}/v1/oauth2/token",
        data=b"grant_type=client_credentials",
        headers={
            "Authorization": f"Basic {credenciales}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    respuesta = paypal_json_request(peticion)
    token = respuesta.get("access_token")
    if not isinstance(token, str) or not token:
        raise PayPalError("PayPal no entregó un token de acceso válido.")
    return token, api_base


def paypal_api(method, path, datos=None, request_id=None):
    token, api_base = paypal_access_token()
    cuerpo = None if datos is None else json.dumps(datos).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if request_id:
        headers["PayPal-Request-Id"] = request_id
    peticion = HttpRequest(
        f"{api_base}{path}",
        data=cuerpo,
        headers=headers,
        method=method,
    )
    return paypal_json_request(peticion)


def crear_orden_paypal(pedido):
    pedido_id = str(pedido["_id"])
    respuesta = paypal_api(
        "POST",
        "/v2/checkout/orders",
        {
            "intent": "CAPTURE",
            "purchase_units": [{
                "custom_id": pedido_id,
                "reference_id": pedido_id,
                "description": pedido["producto"][:127],
                "amount": {
                    "currency_code": MONEDA_PAGO,
                    "value": formatear_precio(pedido["total_centavos"]),
                },
            }],
            "application_context": {
                "brand_name": "ELECTRO TECH",
                "user_action": "PAY_NOW",
                "return_url": url_publica(
                    "retorno_pago_paypal",
                    pedido_id=pedido_id,
                    return_key=pedido["return_key"],
                ),
                "cancel_url": url_publica(
                    "cancelar_pago_paypal",
                    pedido_id=pedido_id,
                    cancel_key=pedido["cancel_key"],
                ),
            },
        },
        request_id=pedido_id,
    )
    if respuesta.get("status") != "CREATED":
        raise PayPalError("PayPal no creó la orden de pago.")
    aprobacion = next(
        (
            enlace.get("href")
            for enlace in respuesta.get("links", [])
            if enlace.get("rel") == "approve"
        ),
        None,
    )
    if not isinstance(aprobacion, str) or not aprobacion.startswith("https://"):
        raise PayPalError("PayPal no proporcionó un enlace de aprobación válido.")
    return respuesta["id"], aprobacion


def validar_captura_paypal(respuesta, pedido):
    if respuesta.get("id") != pedido.get("paypal_order_id"):
        return None
    unidades = respuesta.get("purchase_units", [])
    if len(unidades) != 1 or unidades[0].get("custom_id") != str(pedido["_id"]):
        return None
    capturas = unidades[0].get("payments", {}).get("captures", [])
    for captura in capturas:
        importe = captura.get("amount", {})
        if captura.get("status") != "COMPLETED":
            continue
        if importe.get("currency_code") != pedido["moneda"]:
            continue
        try:
            importe_centavos = precio_a_centavos(importe.get("value"))
        except ValueError:
            continue
        if importe_centavos == pedido["total_centavos"]:
            return captura.get("id")
    return None


def datos_pago_json(pedido):
    return {
        "pedido_id": str(pedido["_id"]),
        "estado": pedido["estado"],
        "total": formatear_precio(pedido["total_centavos"]),
        "moneda": pedido["moneda"],
        "qr_url": url_for(
            "codigo_qr_pago_paypal",
            token=pedido["qr_token"],
        ),
        "aprobacion_url": pedido["paypal_approval_url"],
        "verificar_url": url_for(
            "retorno_pago_paypal",
            pedido_id=str(pedido["_id"]),
            return_key=pedido["return_key"],
            token=pedido["paypal_order_id"],
        ),
    }


@app.route("/producto/<id>/qr.png")
def codigo_qr(id):
    buscar_alumno(id)
    imagen = qrcode.make(enlace_ficha_producto(id))
    archivo = BytesIO()
    imagen.save(archivo, format="PNG")
    archivo.seek(0)
    return send_file(archivo, mimetype="image/png")


@app.route("/pagos/paypal/qr/<token>.png")
def codigo_qr_pago_paypal(token):
    pedido = pedidos.find_one({"qr_token": token})
    if pedido is None or pedido.get("estado") not in {
        "creando",
        "pendiente",
        "capturando",
    }:
        abort(404, description="El código de pago ya no está disponible.")
    imagen = qrcode.make(pedido["paypal_approval_url"])
    archivo = BytesIO()
    imagen.save(archivo, format="PNG")
    archivo.seek(0)
    return send_file(
        archivo,
        mimetype="image/png",
        max_age=0,
        headers={"Cache-Control": "no-store"},
    )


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
            existencias_actuales=alumno.get("existencias", 0),
            precio_actual_centavos=obtener_precio_centavos(alumno),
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
    alumno["precio"] = formatear_precio(obtener_precio_centavos(alumno))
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


@app.errorhandler(PayPalError)
def error_paypal(error):
    app.logger.warning("PayPal request failed: %s", error)
    mensaje = str(error)
    if request.path.startswith("/api/"):
        return jsonify({"error": mensaje}), 502
    return render_template("error.html", mensaje=mensaje), 502


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(409)
@app.errorhandler(410)
@app.errorhandler(502)
@app.errorhandler(503)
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
        ahora = ahora_utc()
        lista = []
        activas = reservas.find({
            "reserva_id": reserva_id,
            "estado": "activa",
        }).sort("creada_en", 1)
        for reserva in activas:
            if reserva["vence_en"] > ahora:
                lista.append(reserva)
                continue
            pago = pedidos.find_one({
                "_id": reserva.get("pago_pedido_id"),
                "estado": "capturando",
            }) if reserva.get("pago_pedido_id") else None
            if pago:
                reserva["_pago_estado"] = "capturando"
                reserva["vence_en"] = ahora + timedelta(minutes=2)
                lista.append(reserva)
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
        existente = reservas.find_one(filtro_reserva, session=sesion)
        if existente and existente.get("pago_pedido_id"):
            return "pago_pendiente"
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
    if reserva == "pago_pendiente":
        abort(409, description="Completa o cancela el pago PayPal antes de modificar la reserva.")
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
        if actual.get("pago_pedido_id"):
            return "pago_pendiente"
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
        pedidos.update_many(
            {
                "reserva_object_id": actual["_id"],
                "estado": {"$in": ["creando", "pendiente", "capturando"]},
            },
            {"$set": {"estado": "cancelado"}},
            session=sesion,
        )
        reservas.delete_one(
            {"_id": actual["_id"], "estado": "activa"},
            session=sesion,
        )
        return True

    resultado_cancelacion = ejecutar_transaccion(cancelar)
    if resultado_cancelacion == "pago_pendiente":
        abort(409, description="Cancela primero el pago pendiente en PayPal.")
    if not resultado_cancelacion:
        abort(404, description="La reserva ya no está activa.")
    return "", 204


@app.route("/api/reservas/<id>/pagar", methods=["POST"])
def api_pagar_reserva(id):
    reserva = buscar_reserva_id(id)
    producto = alumnos.find_one({"_id": reserva["producto_id"]})
    if producto is None:
        abort(409, description="El producto de la reserva ya no está disponible.")
    precio_centavos = obtener_precio_centavos(producto)
    if precio_centavos < 1:
        abort(409, description="Asigna un precio mayor que cero antes de pagar.")
    paypal_configuracion()

    pedido_id_actual = reserva.get("pago_pedido_id")
    if pedido_id_actual:
        pedido_actual = pedidos.find_one({"_id": pedido_id_actual})
        if pedido_actual and pedido_actual.get("estado") == "pendiente":
            return jsonify(datos_pago_json(pedido_actual))
        if pedido_actual and pedido_actual.get("estado") in {"creando", "capturando"}:
            abort(409, description="Ya se está preparando el pago de esta reserva.")

    pedido = {
        "_id": ObjectId(),
        "reserva_object_id": reserva["_id"],
        "reserva_id": reserva["reserva_id"],
        "producto_id": reserva["producto_id"],
        "producto": producto["nombre"],
        "cantidad": reserva["cantidad"],
        "precio_unitario_centavos": precio_centavos,
        "total_centavos": precio_centavos * reserva["cantidad"],
        "moneda": MONEDA_PAGO,
        "estado": "creando",
        "creada_en": ahora_utc(),
        "qr_token": uuid.uuid4().hex,
        "cancel_key": uuid.uuid4().hex,
        "return_key": uuid.uuid4().hex,
    }
    pedidos.insert_one(pedido)
    reclamada = reservas.update_one(
        {
            "_id": reserva["_id"],
            "reserva_id": reserva["reserva_id"],
            "estado": "activa",
            "vence_en": {"$gt": ahora_utc()},
            "$or": [
                {"pago_pedido_id": {"$exists": False}},
                {"pago_pedido_id": None},
            ],
        },
        {"$set": {"pago_pedido_id": pedido["_id"]}},
    )
    if reclamada.modified_count != 1:
        pedidos.update_one(
            {"_id": pedido["_id"]},
            {"$set": {"estado": "cancelado"}},
        )
        actual = reservas.find_one({"_id": reserva["_id"]})
        pedido_id_actual = actual.get("pago_pedido_id") if actual else None
        pedido_actual = (
            pedidos.find_one({"_id": pedido_id_actual})
            if pedido_id_actual
            else None
        )
        if pedido_actual and pedido_actual.get("estado") == "pendiente":
            return jsonify(datos_pago_json(pedido_actual))
        abort(409, description="La reserva cambió y ya no puede iniciar el pago.")

    try:
        paypal_order_id, approval_url = crear_orden_paypal(pedido)
    except PayPalError:
        pedidos.update_one(
            {"_id": pedido["_id"], "estado": "creando"},
            {"$set": {"estado": "error"}},
        )
        reservas.update_one(
            {"_id": reserva["_id"], "pago_pedido_id": pedido["_id"]},
            {"$unset": {"pago_pedido_id": ""}},
        )
        raise

    pedidos.update_one(
        {"_id": pedido["_id"], "estado": "creando"},
        {
            "$set": {
                "estado": "pendiente",
                "paypal_order_id": paypal_order_id,
                "paypal_approval_url": approval_url,
            }
        },
    )
    pedido.update({
        "estado": "pendiente",
        "paypal_order_id": paypal_order_id,
        "paypal_approval_url": approval_url,
    })
    return jsonify(datos_pago_json(pedido)), 201


@app.route("/api/reservas/<id>/confirmar", methods=["POST"])
def api_confirmar_reserva(id):
    abort(
        410,
        description="La confirmación directa fue sustituida por el pago con PayPal.",
    )


@app.route("/api/pagos/paypal/<pedido_id>")
def api_estado_pago_paypal(pedido_id):
    if not ObjectId.is_valid(pedido_id):
        abort(404, description="El pago no existe.")
    reserva_id = obtener_reserva_id()
    pedido = pedidos.find_one({
        "_id": ObjectId(pedido_id),
        "reserva_id": reserva_id,
    })
    if pedido is None:
        abort(404, description="El pago no existe.")
    respuesta = {"pedido_id": str(pedido["_id"]), "estado": pedido["estado"]}
    if pedido.get("estado") in {"pendiente", "capturando"}:
        respuesta.update(datos_pago_json(pedido))
    return jsonify(respuesta)


@app.route("/pagos/paypal/retorno")
def retorno_pago_paypal():
    pedido_id = request.args.get("pedido_id", "")
    paypal_order_id = request.args.get("token", "")
    if not ObjectId.is_valid(pedido_id):
        abort(404, description="No encontramos el pedido de pago.")
    pedido = pedidos.find_one({"_id": ObjectId(pedido_id)})
    if pedido is None:
        abort(404, description="No encontramos el pedido de pago.")
    if request.args.get("return_key") != pedido.get("return_key"):
        abort(404, description="No encontramos el pedido de pago.")
    if pedido.get("estado") == "pagado":
        return render_template(
            "pago_resultado.html",
            pedido=pedido,
            exito=True,
            mensaje="El pago fue confirmado por PayPal.",
        )
    if (
        pedido.get("estado") not in {"pendiente", "capturando"}
        or paypal_order_id != pedido.get("paypal_order_id")
    ):
        return render_template(
            "pago_resultado.html",
            pedido=pedido,
            exito=False,
            mensaje="El pago no está pendiente o el enlace de retorno no coincide.",
        )

    def proteger_reserva(sesion):
        actual_pedido = pedidos.find_one(
            {
                "_id": pedido["_id"],
                "estado": {"$in": ["pendiente", "capturando"]},
            },
            session=sesion,
        )
        if actual_pedido is None:
            return False
        filtro_reserva = {
            "_id": pedido["reserva_object_id"],
            "reserva_id": pedido["reserva_id"],
            "pago_pedido_id": pedido["_id"],
            "estado": "activa",
        }
        if actual_pedido["estado"] == "pendiente":
            filtro_reserva["vence_en"] = {"$gt": ahora_utc()}
        actual = reservas.find_one(filtro_reserva, session=sesion)
        if actual is None:
            return False
        if actual_pedido["estado"] == "pendiente":
            pedidos.update_one(
                {"_id": actual_pedido["_id"], "estado": "pendiente"},
                {"$set": {"estado": "capturando"}},
                session=sesion,
            )
        resultado = reservas.update_one(
            {"_id": actual["_id"], "estado": "activa"},
            {
                "$set": {
                    "vence_en": ahora_utc() + timedelta(minutes=2),
                }
            },
            session=sesion,
        )
        return resultado.modified_count == 1

    if not ejecutar_transaccion(proteger_reserva):
        return render_template(
            "pago_resultado.html",
            pedido=pedido,
            exito=False,
            mensaje="La reserva venció antes de que PayPal pudiera confirmar el pago.",
        )
    pedido = pedidos.find_one({"_id": pedido["_id"]})

    try:
        captura_respuesta = paypal_api(
            "POST",
            f"/v2/checkout/orders/{quote(paypal_order_id, safe='')}/capture",
            {},
            request_id=f"{pedido_id}-capture",
        )
    except PayPalError as error:
        return render_template(
            "pago_resultado.html",
            pedido=pedido,
            exito=False,
            mensaje=(
                f"{error} El estado sigue en verificación; recarga esta página "
                "para reintentar sin generar otro cobro."
            ),
        )
    captura_id = validar_captura_paypal(captura_respuesta, pedido)
    if not captura_id:
        app.logger.error("PayPal capture did not match local order %s.", pedido_id)
        return render_template(
            "pago_resultado.html",
            pedido=pedido,
            exito=False,
            mensaje="PayPal no confirmó el importe esperado. Contacta con la tienda.",
        )

    def registrar_pago(sesion):
        actual_pedido = pedidos.find_one(
            {"_id": pedido["_id"], "estado": "capturando"},
            session=sesion,
        )
        if actual_pedido is None:
            return False
        actual_reserva = reservas.find_one(
            {
                "_id": actual_pedido["reserva_object_id"],
                "reserva_id": actual_pedido["reserva_id"],
                "pago_pedido_id": actual_pedido["_id"],
                "estado": "activa",
                "vence_en": {"$gt": ahora_utc()},
            },
            session=sesion,
        )
        if actual_reserva is None:
            return False
        resultado = alumnos.update_one(
            {
                "_id": actual_pedido["producto_id"],
                "existencias": {"$gte": actual_pedido["cantidad"]},
                "reservadas": {"$gte": actual_pedido["cantidad"]},
            },
            {
                "$inc": {
                    "existencias": -actual_pedido["cantidad"],
                    "reservadas": -actual_pedido["cantidad"],
                }
            },
            session=sesion,
        )
        if resultado.modified_count != 1:
            raise RuntimeError("No se pudo descontar el inventario pagado.")
        actualizado = pedidos.update_one(
            {"_id": actual_pedido["_id"], "estado": "capturando"},
            {
                "$set": {
                    "estado": "pagado",
                    "pagado_en": ahora_utc(),
                    "paypal_capture_id": captura_id,
                }
            },
            session=sesion,
        )
        if actualizado.modified_count != 1:
            raise RuntimeError("No se pudo registrar el pago confirmado.")
        reservas.delete_one(
            {"_id": actual_reserva["_id"], "estado": "activa"},
            session=sesion,
        )
        return True

    if not ejecutar_transaccion(registrar_pago):
        pedido_actualizado = pedidos.find_one({"_id": pedido["_id"]})
        if not pedido_actualizado or pedido_actualizado.get("estado") != "pagado":
            app.logger.error(
                "PayPal payment %s was captured after its reservation became invalid.",
                pedido_id,
            )
            return render_template(
                "pago_resultado.html",
                pedido=pedido,
                exito=False,
                mensaje=(
                    "PayPal recibió el pago, pero la reserva ya no estaba vigente. "
                    "Contacta con la tienda para resolverlo."
                ),
            )
        pedido = pedido_actualizado
    else:
        pedido = pedidos.find_one({"_id": pedido["_id"]})

    return render_template(
        "pago_resultado.html",
        pedido=pedido,
        exito=True,
        mensaje="El pago fue confirmado por PayPal.",
    )


@app.route("/pagos/paypal/cancelado")
def cancelar_pago_paypal():
    pedido_id = request.args.get("pedido_id", "")
    cancel_key = request.args.get("cancel_key", "")
    if not ObjectId.is_valid(pedido_id):
        abort(404, description="No encontramos el pedido de pago.")
    pedido = pedidos.find_one({
        "_id": ObjectId(pedido_id),
        "cancel_key": cancel_key,
    })
    if pedido is None:
        abort(404, description="No encontramos el pedido de pago.")
    def cancelar(sesion):
        actual = pedidos.find_one(
            {"_id": pedido["_id"], "estado": "pendiente"},
            session=sesion,
        )
        if actual is None:
            return False
        pedidos.update_one(
            {"_id": actual["_id"], "estado": "pendiente"},
            {"$set": {"estado": "cancelado"}},
            session=sesion,
        )
        reservas.update_one(
            {
                "_id": actual["reserva_object_id"],
                "pago_pedido_id": actual["_id"],
            },
            {"$unset": {"pago_pedido_id": ""}},
            session=sesion,
        )
        return True

    if ejecutar_transaccion(cancelar):
        pedido["estado"] = "cancelado"
    else:
        pedido = pedidos.find_one({"_id": pedido["_id"]})
    if pedido.get("estado") == "pagado":
        return render_template(
            "pago_resultado.html",
            pedido=pedido,
            exito=True,
            mensaje="El pago ya fue confirmado por PayPal.",
        )
    if pedido.get("estado") == "cancelado":
        mensaje = "El pago fue cancelado. La reserva sigue activa hasta que venza."
    elif pedido.get("estado") == "expirado":
        mensaje = "La reserva venció antes de completar el pago."
    else:
        mensaje = "El pago está en verificación y no puede cancelarse todavía."
    return render_template(
        "pago_resultado.html",
        pedido=pedido,
        exito=False,
        mensaje=mensaje,
    )


@app.route("/ayuda")
def ayuda():
    fecha = datetime.now().strftime("%d/%m/%Y")
    return render_template("ayuda.html", fecha=fecha)


def producto_json(producto):
    existencias = producto.get("existencias", 0)
    reservadas = producto.get("reservadas", 0)
    precio_centavos = obtener_precio_centavos(producto)
    return {
        "id": str(producto["_id"]),
        "nombre": producto["nombre"],
        "categoria": producto["categoria"],
        "estado": producto["estado"],
        "precio": formatear_precio(precio_centavos),
        "moneda": MONEDA_PAGO,
        "existencias": existencias,
        "reservadas": reservadas,
        "disponibles": max(0, existencias - reservadas),
    }


def leer_json(existencias_actuales=0, precio_actual_centavos=0):
    datos = request.get_json(silent=True)
    if not isinstance(datos, dict):
        abort(400, description="Envía un objeto JSON válido.")
    return leer_formulario(
        datos,
        existencias_actuales,
        precio_actual_centavos,
    )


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
        datos = leer_json(
            producto.get("existencias", 0),
            obtener_precio_centavos(producto),
        )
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
