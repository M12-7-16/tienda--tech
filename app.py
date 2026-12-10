from io import BytesIO
from decimal import Decimal, InvalidOperation
from functools import wraps

from PIL import Image, ImageOps, UnidentifiedImageError
import qrcode
from flask import (
    Flask,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from pymongo import MongoClient
from pymongo.errors import (
    CollectionInvalid,
    DuplicateKeyError,
    PyMongoError,
)
from bson import ObjectId
from datetime import datetime, timedelta, timezone
import os
from threading import Lock
from urllib.parse import urlsplit
import uuid
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)
secret_key = os.environ.get("FLASK_SECRET_KEY")
if os.environ.get("RENDER") and not secret_key:
    raise RuntimeError("Configura FLASK_SECRET_KEY en Render.")
app.secret_key = secret_key or os.urandom(32)
cookie_secure = os.environ.get("FLASK_COOKIE_SECURE")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(
        cookie_secure.lower() == "true"
        if cookie_secure is not None
        else bool(os.environ.get("RENDER"))
    ),
)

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
usuarios = base_datos["usuarios"]
DURACION_RESERVA_MINUTOS = 5
MAX_PRECIO_CENTAVOS = 9_999_999_999
MAX_IMAGEN_BYTES = 5 * 1024 * 1024
MAX_IMAGEN_PIXELES = 20_000_000
app.config["MAX_CONTENT_LENGTH"] = MAX_IMAGEN_BYTES + 64 * 1024

_inicializacion_lock = Lock()
_base_datos_inicializada = False


def consolidar_reservas_repetidas():
    grupos = reservas.aggregate([
        {
            "$match": {
                "estado": "activa",
                "folio": {"$exists": False},
            }
        },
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
                    {
                        "_id": {"$in": ids},
                        "estado": "activa",
                        "folio": {"$exists": False},
                    },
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


def crear_folio(reserva_id, creada_en):
    return f"ET-{creada_en.strftime('%y%m%d')}-{str(reserva_id).upper()}"


def migrar_reservas_existentes():
    for reserva in reservas.find({"folio": {"$exists": False}}):
        creada_en = reserva.get("creada_en") or ahora_utc()
        usuario = usuarios.find_one(
            {"reserva_id": reserva.get("reserva_id")},
            {"nombre": 1},
        )
        producto = alumnos.find_one(
            {"_id": reserva["producto_id"]},
            {"nombre": 1},
        )
        actualizacion = {
            "folio": crear_folio(reserva["_id"], creada_en),
            "visitante": usuario.get("nombre", "Visitante") if usuario else "Visitante",
            "producto": producto.get("nombre", "Producto") if producto else "Producto",
            "actualizada_en": creada_en,
        }
        if usuario:
            actualizacion["usuario_id"] = usuario["_id"]
        reservas.update_one(
            {"_id": reserva["_id"], "folio": {"$exists": False}},
            {"$set": actualizacion},
        )


def inicializar_base_datos():
    global _base_datos_inicializada
    if _base_datos_inicializada:
        return
    with _inicializacion_lock:
        if _base_datos_inicializada:
            return
        nombres_colecciones = base_datos.list_collection_names()
        for nombre in ("reservas", "usuarios"):
            if nombre not in nombres_colecciones:
                try:
                    base_datos.create_collection(nombre)
                except CollectionInvalid:
                    if nombre not in base_datos.list_collection_names():
                        raise
        consolidar_reservas_repetidas()
        for indice in reservas.list_indexes():
            if (
                indice.get("unique")
                and dict(indice["key"]) == {"reserva_id": 1, "producto_id": 1}
            ):
                reservas.drop_index(indice["name"])
        reservas.create_index([("estado", 1), ("vence_en", 1)])
        reservas.create_index([("reserva_id", 1), ("estado", 1)])
        reservas.create_index("vence_en")
        usuarios.create_index("correo", unique=True)
        usuarios.create_index("reserva_id", unique=True)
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
        alumnos.update_many(
            {"descripcion": {"$exists": False}},
            {"$set": {"descripcion": ""}},
        )
        alumnos.update_many(
            {"descripcion": None},
            {"$set": {"descripcion": ""}},
        )
        reservas.update_many(
            {"pago_pedido_id": {"$exists": True}},
            {"$unset": {"pago_pedido_id": ""}},
        )
        migrar_reservas_existentes()
        reservas.create_index("folio", unique=True)
        reservas.create_index([("actualizada_en", -1)])
        reservas.create_index([("creada_en", -1)])
        correo_admin = os.environ.get("ADMIN_EMAIL", "").strip().lower()
        contrasena_admin = os.environ.get("ADMIN_PASSWORD", "")
        if bool(correo_admin) != bool(contrasena_admin):
            raise RuntimeError(
                "Configura ADMIN_EMAIL y ADMIN_PASSWORD para habilitar "
                "el panel de administración."
            )
        if not correo_admin:
            raise RuntimeError(
                "Configura ADMIN_EMAIL y ADMIN_PASSWORD para habilitar "
                "el panel de administración."
            )
        if len(contrasena_admin) < 12:
            raise RuntimeError("ADMIN_PASSWORD debe tener al menos 12 caracteres.")
        admin = usuarios.find_one({"correo": correo_admin})
        if admin is None:
            usuarios.insert_one({
                "nombre": "Administrador",
                "correo": correo_admin,
                "direccion": "",
                "contrasena": generate_password_hash(contrasena_admin),
                "rol": "admin",
                "reserva_id": uuid.uuid4().hex,
                "creada_en": ahora_utc(),
            })
        elif admin.get("rol") != "admin":
            usuarios.update_one(
                {"_id": admin["_id"]},
                {"$set": {"rol": "admin"}},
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
            actualizado = reservas.update_one(
                {"_id": actual["_id"], "estado": "activa"},
                {
                    "$set": {
                        "estado": "vencida",
                        "actualizada_en": ahora_utc(),
                    }
                },
                session=sesion,
            )
            if actualizado.modified_count != 1:
                raise RuntimeError("No se pudo registrar la reserva vencida.")

        ejecutar_transaccion(liberar)


@app.before_request
def limpiar_reservas_vencidas():
    endpoints_con_base_datos = {
        "inicio",
        "ver_carrito",
        "ficha_producto",
        "imagen_producto",
        "codigo_qr",
        "agregar",
        "editar",
        "eliminar",
        "registro",
        "iniciar_sesion",
        "cerrar_sesion",
        "admin_panel",
        "validador",
        "api_reservas",
        "api_cancelar_reserva",
        "api_validar_reserva",
        "api_productos",
        "api_producto",
    }
    if request.endpoint not in endpoints_con_base_datos:
        return
    inicializar_base_datos()
    if (
        request.path == "/"
        or request.path == "/carrito"
        or request.path == "/admin"
        or request.path == "/validador"
        or request.path.startswith("/api/reservas")
        or request.path.startswith("/api/admin/reservas")
        or request.path.startswith("/api/productos")
    ):
        liberar_reservas_vencidas()


def obtener_reserva_id():
    usuario = obtener_usuario_actual()
    if usuario is None:
        abort(401, description="Inicia sesión para consultar o crear reservas.")
    return usuario["reserva_id"]


def obtener_usuario_actual():
    if hasattr(g, "usuario"):
        return g.usuario
    usuario_id = session.get("usuario_id")
    if not isinstance(usuario_id, str) or not ObjectId.is_valid(usuario_id):
        g.usuario = None
        return None
    g.usuario = usuarios.find_one(
        {"_id": ObjectId(usuario_id)},
        {"contrasena": 0, "direccion": 0},
    )
    return g.usuario


def es_ruta_local(ruta):
    if not isinstance(ruta, str):
        return False
    analizada = urlsplit(ruta)
    return (
        not analizada.scheme
        and not analizada.netloc
        and analizada.path.startswith("/")
        and not analizada.path.startswith("//")
        and "\\" not in ruta
    )


def requiere_admin(vista):
    @wraps(vista)
    def protegida(*args, **kwargs):
        usuario = obtener_usuario_actual()
        if usuario is None:
            if request.path.startswith("/api/"):
                abort(401, description="Inicia sesión como administrador.")
            return redirect(url_for("iniciar_sesion", next=request.url))
        if usuario.get("rol") != "admin":
            abort(403, description="No tienes permiso para administrar productos.")
        return vista(*args, **kwargs)

    return protegida


def autorizar_admin_api():
    usuario = obtener_usuario_actual()
    if usuario is None:
        abort(401, description="Inicia sesión como administrador.")
    if usuario.get("rol") != "admin":
        abort(403, description="No tienes permiso para administrar productos.")


def leer_datos_registro(datos):
    nombre = datos.get("nombre", "")
    correo = datos.get("correo", "")
    direccion = datos.get("direccion", "")
    contrasena = datos.get("contrasena", "")
    if not all(
        isinstance(valor, str)
        for valor in (nombre, correo, direccion, contrasena)
    ):
        raise ValueError("Completa todos los campos con texto válido.")
    nombre = nombre.strip()
    correo = correo.strip().lower()
    direccion = direccion.strip()
    if correo.count("@") == 1:
        parte_local, dominio = correo.split("@", 1)
    else:
        parte_local, dominio = "", ""
    if not nombre or len(nombre) > 80:
        raise ValueError("El nombre es obligatorio y no debe superar 80 caracteres.")
    if (
        len(correo) > 254
        or not parte_local
        or len(parte_local) > 64
        or "." not in dominio
        or any(not etiqueta for etiqueta in dominio.split("."))
        or any(caracter.isspace() for caracter in correo)
    ):
        raise ValueError("Ingresa un correo electrónico válido.")
    if not direccion or len(direccion) > 250:
        raise ValueError("La dirección es obligatoria y no debe superar 250 caracteres.")
    if len(contrasena) < 8 or len(contrasena) > 128:
        raise ValueError("La contraseña debe tener entre 8 y 128 caracteres.")
    return {
        "nombre": nombre,
        "correo": correo,
        "direccion": direccion,
        "contrasena": contrasena,
    }


def redirect_seguro(ruta, defecto):
    return redirect(ruta if es_ruta_local(ruta) else defecto)


@app.context_processor
def inyectar_usuario():
    usuario = getattr(g, "usuario", None)
    if usuario is None and session.get("usuario_id"):
        usuario = obtener_usuario_actual()
    g.usuario = usuario
    return {
        "usuario": usuario,
        "es_admin": bool(usuario and usuario.get("rol") == "admin"),
    }


@app.before_request
def cargar_usuario():
    if request.endpoint in {"static", "service_worker"}:
        g.usuario = None
        return
    if session.get("usuario_id"):
        g.usuario = obtener_usuario_actual()
    else:
        g.usuario = None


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
        "folio": reserva.get("folio", crear_folio(reserva["_id"], reserva["creada_en"])),
        "reserva_id": reserva["reserva_id"],
        "producto_id": str(reserva["producto_id"]),
        "producto": reserva.get(
            "producto",
            producto["nombre"] if producto else "Producto",
        ),
        "cantidad": reserva["cantidad"],
        "estado": reserva["estado"],
        "creada_en": reserva["creada_en"].isoformat(),
        "actualizada_en": reserva.get(
            "actualizada_en",
            reserva["creada_en"],
        ).isoformat(),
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
    descripcion = datos.get("descripcion", "")
    if not isinstance(descripcion, str):
        abort(400, description="La descripción debe contener texto.")
    descripcion = descripcion.strip()
    if len(descripcion) > 2000:
        abort(400, description="La descripción no puede superar 2000 caracteres.")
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
        "descripcion": descripcion,
        "estado": estado,
        "existencias": existencias,
        "precio_centavos": precio_centavos,
    }


def leer_imagen_producto(archivo):
    if archivo is None or not archivo.filename:
        return {}
    contenido = archivo.stream.read(MAX_IMAGEN_BYTES + 1)
    if len(contenido) > MAX_IMAGEN_BYTES:
        abort(400, description="La imagen no puede superar 5 MB.")
    try:
        with Image.open(BytesIO(contenido)) as imagen:
            if imagen.format not in {"JPEG", "PNG", "WEBP"}:
                abort(
                    400,
                    description="La imagen debe ser JPG, PNG o WebP.",
                )
            if imagen.width * imagen.height > MAX_IMAGEN_PIXELES:
                abort(
                    400,
                    description="La imagen excede el tamaño de píxeles permitido.",
                )
            imagen = ImageOps.exif_transpose(imagen)
            imagen.load()
            imagen.thumbnail((1600, 1600))
            if imagen.mode != "RGB":
                imagen = imagen.convert("RGB")
            salida = BytesIO()
            imagen.save(salida, format="JPEG", quality=85, optimize=True)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        abort(400, description="El archivo seleccionado no es una imagen válida.")
    imagen_bytes = salida.getvalue()
    if len(imagen_bytes) > MAX_IMAGEN_BYTES:
        abort(400, description="La imagen optimizada no puede superar 5 MB.")
    return {
        "imagen": imagen_bytes,
        "imagen_tipo": "image/jpeg",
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
        producto["imagen_url"] = (
            url_for("imagen_producto", id=producto["_id"])
            if producto.get("imagen")
            else None
        )
    return render_template("index.html", alumnos=lista)


@app.route("/registro", methods=["GET", "POST"])
def registro():
    siguiente = request.values.get("next", "")
    if request.method == "POST":
        try:
            datos = leer_datos_registro(request.form)
        except ValueError as error:
            return render_template(
                "registro.html",
                error=str(error),
                datos=request.form,
                siguiente=siguiente,
            ), 400
        reserva_id = uuid.uuid4().hex
        try:
            resultado = usuarios.insert_one({
                "nombre": datos["nombre"],
                "correo": datos["correo"],
                "direccion": datos["direccion"],
                "contrasena": generate_password_hash(datos["contrasena"]),
                "rol": "usuario",
                "reserva_id": reserva_id,
                "creada_en": ahora_utc(),
            })
        except DuplicateKeyError:
            return render_template(
                "registro.html",
                error="Ya existe una cuenta con ese correo electrónico.",
                datos=request.form,
                siguiente=siguiente,
            ), 409
        session.clear()
        session["usuario_id"] = str(resultado.inserted_id)
        session["reserva_id"] = reserva_id
        return redirect_seguro(siguiente, url_for("inicio"))
    return render_template(
        "registro.html",
        datos={},
        siguiente=siguiente,
    )


@app.route("/iniciar-sesion", methods=["GET", "POST"])
def iniciar_sesion():
    siguiente = request.values.get("next", "")
    if request.method == "POST":
        correo = request.form.get("correo", "").strip().lower()
        contrasena = request.form.get("contrasena", "")
        usuario = usuarios.find_one({"correo": correo})
        if (
            usuario is None
            or not isinstance(contrasena, str)
            or not check_password_hash(usuario["contrasena"], contrasena)
        ):
            return render_template(
                "iniciar_sesion.html",
                error="El correo o la contraseña no son correctos.",
                siguiente=siguiente,
            ), 401
        session.clear()
        session["usuario_id"] = str(usuario["_id"])
        session["reserva_id"] = usuario["reserva_id"]
        return redirect_seguro(siguiente, url_for("inicio"))
    return render_template(
        "iniciar_sesion.html",
        siguiente=siguiente,
    )


@app.route("/cerrar-sesion", methods=["POST"])
def cerrar_sesion():
    session.clear()
    return redirect(url_for("inicio"))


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
    producto["imagen_url"] = (
        url_for("imagen_producto", id=producto["_id"])
        if producto.get("imagen")
        else None
    )
    return render_template("producto.html", producto=producto)


@app.route("/producto/<id>/imagen")
def imagen_producto(id):
    producto = buscar_alumno(id)
    if not producto.get("imagen"):
        abort(404, description="Este producto no tiene una imagen de referencia.")
    respuesta = send_file(
        BytesIO(producto["imagen"]),
        mimetype=producto.get("imagen_tipo", "image/jpeg"),
        max_age=3600,
        conditional=True,
    )
    respuesta.headers["X-Content-Type-Options"] = "nosniff"
    return respuesta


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


@app.route("/admin")
@requiere_admin
def admin_panel():
    lista = list(alumnos.find().sort("nombre", 1))
    for producto in lista:
        producto["precio"] = formatear_precio(obtener_precio_centavos(producto))
        producto["disponibles"] = max(
            0,
            int(producto.get("existencias", 0))
            - int(producto.get("reservadas", 0)),
        )
        producto["cupos_disponibles"] = (
            producto["disponibles"]
            if producto.get("estado") == "Disponible"
            else 0
        )
    unidades_por_producto = {
        str(elemento["_id"]): elemento["unidades"]
        for elemento in reservas.aggregate([
            {
                "$match": {
                    "creada_en": {"$gte": ahora_utc() - timedelta(days=30)},
                }
            },
            {
                "$group": {
                    "_id": "$producto_id",
                    "unidades": {"$sum": "$cantidad"},
                }
            },
        ])
    }
    for producto in lista:
        producto["demanda"] = unidades_por_producto.get(str(producto["_id"]), 0)
    lista_demanda = sorted(
        lista,
        key=lambda producto: (-producto["demanda"], producto["nombre"].casefold()),
    )
    recientes = list(
        reservas.find().sort("actualizada_en", -1).limit(12)
    )
    for reserva in recientes:
        actualizada = reserva.get("actualizada_en") or reserva.get("creada_en")
        reserva["actualizada_texto"] = formatear_fecha_movimiento(actualizada)
    return render_template(
        "admin.html",
        alumnos=lista,
        recientes=recientes,
        demanda=lista_demanda,
    )


def formatear_fecha_movimiento(fecha):
    if fecha.tzinfo is None:
        fecha = fecha.replace(tzinfo=timezone.utc)
    texto = fecha.astimezone().strftime("%d/%m/%y, %I:%M %p")
    return texto.replace("AM", "a.m.").replace("PM", "p.m.")


@app.route("/agregar", methods=["POST"])
@requiere_admin
def agregar():
    datos = leer_formulario()
    datos.update(leer_imagen_producto(request.files.get("imagen")))
    datos["reservadas"] = 0
    alumnos.insert_one(datos)
    return redirect(url_for("admin_panel"))

@app.route("/editar/<id>", methods=["GET", "POST"])
@requiere_admin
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
        return redirect(url_for("admin_panel"))
    alumno["precio"] = formatear_precio(obtener_precio_centavos(alumno))
    return render_template("editar.html", alumno=alumno)

@app.route("/eliminar/<id>", methods=["POST"])
@requiere_admin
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
    app.logger.error(
        "Error de MongoDB en %s: %s",
        request.endpoint,
        type(error).__name__,
    )
    mensaje = "No fue posible conectar con la base de datos."
    if request.path.startswith("/api/"):
        return jsonify({"error": mensaje}), 503
    return render_template("error.html", mensaje=mensaje), 503


@app.errorhandler(400)
@app.errorhandler(401)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(409)
@app.errorhandler(413)
@app.errorhandler(503)
def error_peticion(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": error.description}), error.code
    return render_template(
        "error.html", mensaje=error.description
    ), error.code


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
        return jsonify([reserva_json(reserva) for reserva in lista])

    datos = request.get_json(silent=True)
    if not isinstance(datos, dict):
        abort(400, description="Envía un objeto JSON válido.")
    cantidad = leer_cantidad(datos)
    producto_id = datos.get("producto_id")
    if not isinstance(producto_id, str) or not ObjectId.is_valid(producto_id):
        abort(400, description="La clave del producto no es válida.")
    producto_object_id = ObjectId(producto_id)
    producto = alumnos.find_one({"_id": producto_object_id})
    if producto is None:
        abort(404, description="Este producto ya no existe.")
    usuario = obtener_usuario_actual()
    if usuario is None:
        abort(401, description="Inicia sesión para reservar un producto.")
    ahora = ahora_utc()
    nueva_reserva_id = ObjectId()
    vence_en = ahora + timedelta(minutes=DURACION_RESERVA_MINUTOS)
    folio = crear_folio(nueva_reserva_id, ahora)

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
        nueva_reserva = {
            "_id": nueva_reserva_id,
            "folio": folio,
            "reserva_id": reserva_id,
            "usuario_id": usuario["_id"],
            "visitante": usuario["nombre"],
            "producto_id": producto_object_id,
            "producto": producto["nombre"],
            "cantidad": cantidad,
            "estado": "activa",
            "creada_en": ahora,
            "actualizada_en": ahora,
            "vence_en": vence_en,
        }
        reservas.insert_one(nueva_reserva, session=sesion)
        return nueva_reserva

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
        actualizado = reservas.update_one(
            {"_id": actual["_id"], "estado": "activa"},
            {
                "$set": {
                    "estado": "cancelada",
                    "actualizada_en": ahora_utc(),
                }
            },
            session=sesion,
        )
        if actualizado.modified_count != 1:
            raise RuntimeError("No se pudo registrar la cancelación de la reserva.")
        return True

    resultado_cancelacion = ejecutar_transaccion(cancelar)
    if not resultado_cancelacion:
        abort(404, description="La reserva ya no está activa.")
    return "", 204


@app.route("/validador")
@requiere_admin
def validador():
    return render_template("validador.html")


@app.route("/api/admin/reservas/validar", methods=["POST"])
@requiere_admin
def api_validar_reserva():
    datos = request.get_json(silent=True)
    folio = datos.get("folio") if isinstance(datos, dict) else None
    if isinstance(folio, str):
        folio = folio.strip().upper()
    if not isinstance(folio, str) or not folio or len(folio) > 48:
        abort(400, description="Ingresa un folio válido.")
    reserva = reservas.find_one({"folio": folio, "estado": "activa"})
    if reserva is None:
        abort(404, description="No hay una reserva activa con ese folio.")

    def utilizar(sesion):
        actual = reservas.find_one(
            {
                "_id": reserva["_id"],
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
            raise RuntimeError("No se pudo descontar el inventario reservado.")
        actualizado = reservas.update_one(
            {"_id": actual["_id"], "estado": "activa"},
            {
                "$set": {
                    "estado": "utilizada",
                    "actualizada_en": ahora_utc(),
                }
            },
            session=sesion,
        )
        if actualizado.modified_count != 1:
            raise RuntimeError("No se pudo registrar la reserva como utilizada.")
        return True

    if not ejecutar_transaccion(utilizar):
        abort(409, description="La reserva venció o ya fue procesada.")
    return jsonify({
        "folio": reserva["folio"],
        "producto": reserva.get("producto", "Producto"),
        "visitante": reserva.get("visitante", "Visitante"),
        "cantidad": reserva["cantidad"],
        "estado": "utilizada",
    })


@app.route("/service-worker.js")
def service_worker():
    respuesta = send_from_directory(
        app.static_folder,
        "service-worker.js",
        mimetype="application/javascript",
    )
    respuesta.headers["Service-Worker-Allowed"] = "/"
    respuesta.headers["Cache-Control"] = "no-cache"
    return respuesta


@app.route("/ayuda")
def ayuda():
    fecha = datetime.now().strftime("%d/%m/%Y")
    return render_template("ayuda.html", fecha=fecha)


def producto_json(producto):
    existencias = producto.get("existencias", 0)
    reservadas = producto.get("reservadas", 0)
    precio_centavos = obtener_precio_centavos(producto)
    datos = {
        "id": str(producto["_id"]),
        "nombre": producto["nombre"],
        "categoria": producto["categoria"],
        "descripcion": producto.get("descripcion", ""),
        "estado": producto["estado"],
        "precio": formatear_precio(precio_centavos),
        "existencias": existencias,
        "reservadas": reservadas,
        "disponibles": max(0, existencias - reservadas),
    }
    if producto.get("imagen"):
        datos["imagen_url"] = url_for(
            "imagen_producto",
            id=producto["_id"],
        )
    return datos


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
        autorizar_admin_api()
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
        autorizar_admin_api()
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
        autorizar_admin_api()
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
