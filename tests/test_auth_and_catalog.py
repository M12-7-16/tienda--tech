import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from bson import ObjectId
from flask import render_template
from PIL import Image
from pymongo.errors import ServerSelectionTimeoutError
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import BadRequest
from werkzeug.security import generate_password_hash

from app import app as flask_app
from app import (
    es_ruta_local,
    formatear_precio,
    crear_folio,
    consolidar_reservas_repetidas,
    inicializar_base_datos,
    leer_datos_registro,
    leer_formulario,
    leer_imagen_producto,
    liberar_reservas_vencidas,
    migrar_reservas_existentes,
    precio_a_centavos,
    producto_json,
)


class RegistroTests(unittest.TestCase):
    def test_normaliza_correo_y_nombre(self):
        datos = leer_datos_registro({
            "nombre": "  Ana Pérez ",
            "correo": " ANA@EXAMPLE.COM ",
            "direccion": " Avenida Central 10 ",
            "contrasena": "contrasena-segura",
        })

        self.assertEqual(datos["nombre"], "Ana Pérez")
        self.assertEqual(datos["correo"], "ana@example.com")
        self.assertEqual(datos["direccion"], "Avenida Central 10")

    def test_rechaza_contrasena_corta_o_correo_invalido(self):
        datos = {
            "nombre": "Ana",
            "correo": "ana@example.com",
            "direccion": "Avenida Central 10",
            "contrasena": "corta",
        }
        with self.assertRaises(ValueError):
            leer_datos_registro(datos)

        datos["contrasena"] = "contrasena-segura"
        datos["correo"] = "no-es-correo"
        with self.assertRaises(ValueError):
            leer_datos_registro(datos)

    def test_rechaza_destinos_de_redireccion_externos(self):
        self.assertTrue(es_ruta_local("/producto/123"))
        self.assertFalse(es_ruta_local("//example.com"))
        self.assertFalse(es_ruta_local("https://example.com"))
        self.assertFalse(es_ruta_local("/\\example.com"))


class AutenticacionTests(unittest.TestCase):
    def setUp(self):
        self.usuario = {
            "_id": ObjectId(),
            "correo": "ana@example.com",
            "contrasena": generate_password_hash("contrasena-segura"),
            "reserva_id": "a" * 32,
            "rol": "usuario",
        }

    def test_inicia_sesion_y_guarda_usuario_en_la_sesion(self):
        with patch("app.inicializar_base_datos"), patch(
            "app.usuarios.find_one", return_value=self.usuario
        ):
            with flask_app.test_client() as cliente_prueba:
                respuesta = cliente_prueba.post(
                    "/iniciar-sesion",
                    data={
                        "correo": "ANA@example.com",
                        "contrasena": "contrasena-segura",
                        "next": "/carrito",
                    },
                )
                self.assertEqual(respuesta.status_code, 302)
                self.assertTrue(respuesta.headers["Location"].endswith("/carrito"))
                with cliente_prueba.session_transaction() as sesion:
                    self.assertEqual(
                        sesion["usuario_id"],
                        str(self.usuario["_id"]),
                    )

    def test_usuario_normal_no_puede_crear_productos_por_api(self):
        with patch("app.inicializar_base_datos"), patch(
            "app.liberar_reservas_vencidas"
        ), patch("app.usuarios.find_one", return_value=self.usuario):
            with flask_app.test_client() as cliente_prueba:
                with cliente_prueba.session_transaction() as sesion:
                    sesion["usuario_id"] = str(self.usuario["_id"])
                    sesion["reserva_id"] = self.usuario["reserva_id"]
                respuesta = cliente_prueba.post(
                    "/api/productos",
                    json={
                        "nombre": "Memoria",
                        "categoria": "Componentes",
                        "estado": "Disponible",
                    },
                )
        self.assertEqual(respuesta.status_code, 403)


class ErrorBaseDatosTests(unittest.TestCase):
    def test_registra_tipo_de_error_mongo_sin_exponerlo_al_usuario(self):
        error = ServerSelectionTimeoutError("detalle interno")
        with patch("app.inicializar_base_datos", side_effect=error):
            with self.assertLogs(flask_app.logger.name, level="ERROR") as registros:
                respuesta = flask_app.test_client().get("/")

        self.assertEqual(respuesta.status_code, 503)
        self.assertIn(
            "ServerSelectionTimeoutError",
            "\n".join(registros.output),
        )
        self.assertNotIn("detalle interno", respuesta.get_data(as_text=True))


class CatalogoTests(unittest.TestCase):
    def test_convierte_pesos_a_centavos_sin_float(self):
        self.assertEqual(precio_a_centavos("249.90"), 24990)
        self.assertEqual(formatear_precio(24990), "249.90")

    def test_rechaza_precio_con_mas_de_dos_decimales(self):
        with self.assertRaises(ValueError):
            precio_a_centavos("12.345")

    def test_lee_descripcion_y_rechaza_la_que_supera_el_limite(self):
        datos = {
            "nombre": "Memoria",
            "categoria": "Componentes",
            "descripcion": "  DDR5 de 16 GB  ",
            "estado": "Disponible",
            "existencias": "3",
            "precio": "249.90",
        }
        producto = leer_formulario(datos)
        self.assertEqual(producto["descripcion"], "DDR5 de 16 GB")

        datos["descripcion"] = "x" * 2001
        with flask_app.test_request_context("/"):
            with self.assertRaises(BadRequest):
                leer_formulario(datos)

    def test_normaliza_imagen_valida_a_jpeg(self):
        archivo_original = BytesIO()
        Image.new("RGBA", (8, 6), (20, 40, 60, 128)).save(
            archivo_original,
            format="PNG",
        )
        archivo = FileStorage(
            stream=BytesIO(archivo_original.getvalue()),
            filename="referencia.png",
        )

        imagen = leer_imagen_producto(archivo)
        with Image.open(BytesIO(imagen["imagen"])) as procesada:
            self.assertEqual(procesada.format, "JPEG")
            self.assertEqual(procesada.size, (8, 6))
        self.assertEqual(imagen["imagen_tipo"], "image/jpeg")

    def test_rechaza_archivos_que_no_son_imagen_o_superan_limite(self):
        archivo_invalido = FileStorage(
            stream=BytesIO(b"<svg></svg>"),
            filename="imagen.svg",
        )
        with flask_app.test_request_context("/"):
            with self.assertRaises(BadRequest):
                leer_imagen_producto(archivo_invalido)

            archivo_grande = FileStorage(
                stream=BytesIO(b"x" * (5 * 1024 * 1024 + 1)),
                filename="imagen.png",
            )
            with self.assertRaises(BadRequest):
                leer_imagen_producto(archivo_grande)

    def test_alta_administra_imagen_en_producto_nuevo(self):
        imagen_original = BytesIO()
        Image.new("RGB", (4, 4), "blue").save(imagen_original, format="PNG")
        administrador = {
            "_id": ObjectId(),
            "rol": "admin",
            "reserva_id": "d" * 32,
        }
        with patch("app.inicializar_base_datos"), patch(
            "app.liberar_reservas_vencidas"
        ), patch("app.usuarios.find_one", return_value=administrador), patch(
            "app.alumnos.insert_one"
        ) as insertar:
            with flask_app.test_client() as cliente_prueba:
                with cliente_prueba.session_transaction() as sesion:
                    sesion["usuario_id"] = str(administrador["_id"])
                respuesta = cliente_prueba.post(
                    "/agregar",
                    data={
                        "nombre": "Memoria",
                        "categoria": "Componentes",
                        "estado": "Disponible",
                        "existencias": "3",
                        "precio": "249.90",
                        "imagen": (
                            BytesIO(imagen_original.getvalue()),
                            "referencia.png",
                        ),
                    },
                )

        self.assertEqual(respuesta.status_code, 302)
        producto_nuevo = insertar.call_args.args[0]
        self.assertEqual(producto_nuevo["imagen_tipo"], "image/jpeg")
        self.assertEqual(producto_nuevo["reservadas"], 0)

    def test_solo_el_formulario_de_alta_ofrece_imagen(self):
        producto_id = ObjectId()
        with flask_app.test_request_context("/"):
            alta = render_template(
                "admin.html",
                alumnos=[],
                recientes=[],
                demanda=[],
            )
            edicion = render_template(
                "editar.html",
                alumno={
                    "_id": producto_id,
                    "nombre": "Memoria",
                    "categoria": "Componentes",
                    "estado": "Disponible",
                    "precio": "249.90",
                    "existencias": 3,
                    "reservadas": 0,
                    "descripcion": "",
                },
            )

        self.assertIn('name="imagen"', alta)
        self.assertIn("Solo para productos nuevos", alta)
        self.assertNotIn('type="file"', edicion)

    def test_imagen_de_producto_se_sirve_con_tipo_seguro(self):
        producto_id = ObjectId()
        producto = {
            "_id": producto_id,
            "imagen": b"contenido-de-imagen",
            "imagen_tipo": "image/jpeg",
        }
        with patch("app.inicializar_base_datos"), patch(
            "app.buscar_alumno", return_value=producto
        ):
            respuesta = flask_app.test_client().get(
                f"/producto/{producto_id}/imagen"
            )

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.mimetype, "image/jpeg")
        self.assertEqual(respuesta.headers["X-Content-Type-Options"], "nosniff")

    def test_producto_legacy_sin_descripcion_se_serializa_sin_error(self):
        producto = producto_json({
            "_id": ObjectId(),
            "nombre": "Memoria",
            "categoria": "Componentes",
            "estado": "Disponible",
            "precio_centavos": 24990,
            "existencias": 3,
            "reservadas": 1,
        })
        self.assertEqual(producto["descripcion"], "")

    def test_ficha_muestra_qr_y_confirmacion_de_reserva(self):
        producto_id = ObjectId()
        producto = {
            "_id": producto_id,
            "nombre": "Memoria",
            "categoria": "Componentes",
            "descripcion": "DDR5 de 16 GB",
            "estado": "Disponible",
            "precio": "249.90",
            "existencias": 3,
            "reservadas": 1,
            "disponibles": 2,
        }
        with flask_app.test_request_context(f"/producto/{producto_id}"):
            html = render_template("producto.html", producto=producto)

        self.assertIn(f"/producto/{producto_id}/qr.png", html)
        self.assertIn("confirmar la reserva", html)
        self.assertIn(f'data-producto-id="{producto_id}"', html)

    def test_qr_del_producto_se_entrega_como_imagen(self):
        producto_id = ObjectId()
        with patch("app.inicializar_base_datos"), patch(
            "app.buscar_alumno",
            return_value={"_id": producto_id},
        ):
            respuesta = flask_app.test_client().get(
                f"/producto/{producto_id}/qr.png"
            )

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.mimetype, "image/png")

    def test_inicializacion_agrega_descripcion_a_productos_anteriores(self):
        with patch("app._base_datos_inicializada", False), patch(
            "app.base_datos.list_collection_names",
            return_value=["reservas", "usuarios"],
        ), patch("app.consolidar_reservas_repetidas"), patch(
            "app.reservas.create_index"
        ), patch(
            "app.reservas.list_indexes",
            return_value=[{
                "name": "reserva_id_1_producto_id_1",
                "key": {"reserva_id": 1, "producto_id": 1},
                "unique": True,
            }],
        ), patch("app.reservas.drop_index") as drop_indice, patch(
            "app.reservas.find",
            return_value=[],
        ), patch("app.reservas.update_many") as migrar_reservas, patch(
            "app.usuarios.create_index"
        ), patch("app.alumnos.update_many") as migrar_productos, patch(
            "app.usuarios.find_one",
            return_value={"_id": ObjectId(), "rol": "admin"},
        ), patch.dict(
            "os.environ",
            {
                "ADMIN_EMAIL": "admin@example.com",
                "ADMIN_PASSWORD": "contrasena-admin-larga",
            },
        ):
            inicializar_base_datos()

        self.assertIn(
            unittest.mock.call(
                {"descripcion": {"$exists": False}},
                {"$set": {"descripcion": ""}},
            ),
            migrar_productos.call_args_list,
        )
        self.assertIn(
            unittest.mock.call(
                {"descripcion": None},
                {"$set": {"descripcion": ""}},
            ),
            migrar_productos.call_args_list,
        )
        self.assertTrue(migrar_reservas.called)
        drop_indice.assert_called_once_with("reserva_id_1_producto_id_1")


class MovimientosTests(unittest.TestCase):
    def setUp(self):
        self.admin = {
            "_id": ObjectId(),
            "nombre": "Admin",
            "correo": "admin@example.com",
            "rol": "admin",
            "reserva_id": "b" * 32,
        }

    def test_folio_es_estable_y_usa_fecha_y_id(self):
        reserva_id = ObjectId("65a000000000000000000001")
        fecha = datetime(2026, 12, 8, tzinfo=timezone.utc)
        self.assertEqual(
            crear_folio(reserva_id, fecha),
            "ET-261208-65A000000000000000000001",
        )

    def test_consolidacion_legacy_no_agrupa_reservas_nuevas(self):
        with patch("app.reservas.aggregate", return_value=[]) as aggregate:
            consolidar_reservas_repetidas()
        filtro = aggregate.call_args.args[0][0]["$match"]
        self.assertEqual(filtro["estado"], "activa")
        self.assertEqual(filtro["folio"], {"$exists": False})

    def test_expiracion_libera_inventario_y_conserva_estado(self):
        reserva = {
            "_id": ObjectId(),
            "producto_id": ObjectId(),
            "cantidad": 2,
            "estado": "activa",
            "vence_en": datetime.now(timezone.utc) - timedelta(minutes=1),
        }
        with patch("app.reservas.find", return_value=[reserva]), patch(
            "app.reservas.find_one", return_value=reserva
        ), patch(
            "app.alumnos.update_one",
            return_value=SimpleNamespace(modified_count=1),
        ), patch(
            "app.reservas.update_one",
            return_value=SimpleNamespace(modified_count=1),
        ) as actualizar, patch(
            "app.ejecutar_transaccion",
            side_effect=lambda operacion: operacion(None),
        ):
            liberar_reservas_vencidas()

        self.assertEqual(
            actualizar.call_args.args[1]["$set"]["estado"],
            "vencida",
        )

    def test_crea_reserva_con_folio_y_datos_del_visitante(self):
        producto_id = ObjectId()
        producto = {
            "_id": producto_id,
            "nombre": "Memoria",
            "estado": "Disponible",
        }
        with patch("app.inicializar_base_datos"), patch(
            "app.liberar_reservas_vencidas"
        ), patch("app.usuarios.find_one", return_value=self.admin), patch(
            "app.alumnos.find_one", return_value=producto
        ), patch(
            "app.alumnos.update_one",
            return_value=SimpleNamespace(modified_count=1),
        ), patch("app.reservas.insert_one") as insertar, patch(
            "app.ejecutar_transaccion",
            side_effect=lambda operacion: operacion(None),
        ):
            with flask_app.test_client() as cliente_prueba:
                with cliente_prueba.session_transaction() as sesion_prueba:
                    sesion_prueba["usuario_id"] = str(self.admin["_id"])
                    sesion_prueba["reserva_id"] = self.admin["reserva_id"]
                respuesta = cliente_prueba.post(
                    "/api/reservas",
                    json={"producto_id": str(producto_id), "cantidad": 2},
                )

        self.assertEqual(respuesta.status_code, 201)
        movimiento = insertar.call_args.args[0]
        self.assertEqual(movimiento["estado"], "activa")
        self.assertEqual(movimiento["visitante"], "Admin")
        self.assertEqual(movimiento["producto"], "Memoria")
        self.assertEqual(movimiento["cantidad"], 2)
        self.assertTrue(movimiento["folio"].startswith("ET-"))

    def test_validador_marca_utilizada_y_descuenta_inventario(self):
        reserva = {
            "_id": ObjectId(),
            "folio": "ET-261208-123",
            "producto_id": ObjectId(),
            "visitante": "Ana",
            "producto": "Memoria",
            "cantidad": 2,
            "estado": "activa",
            "vence_en": datetime.now(timezone.utc) + timedelta(minutes=2),
        }
        with patch("app.inicializar_base_datos"), patch(
            "app.liberar_reservas_vencidas"
        ), patch("app.usuarios.find_one", return_value=self.admin), patch(
            "app.reservas.find_one", return_value=reserva
        ), patch(
            "app.alumnos.update_one",
            return_value=SimpleNamespace(modified_count=1),
        ) as descontar, patch(
            "app.reservas.update_one",
            return_value=SimpleNamespace(modified_count=1),
        ) as actualizar, patch(
            "app.ejecutar_transaccion",
            side_effect=lambda operacion: operacion(None),
        ):
            with flask_app.test_client() as cliente_prueba:
                with cliente_prueba.session_transaction() as sesion_prueba:
                    sesion_prueba["usuario_id"] = str(self.admin["_id"])
                respuesta = cliente_prueba.post(
                    "/api/admin/reservas/validar",
                    json={"folio": reserva["folio"].lower()},
                )

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.json["estado"], "utilizada")
        self.assertEqual(
            descontar.call_args.args[1]["$inc"],
            {"existencias": -2, "reservadas": -2},
        )
        self.assertEqual(
            actualizar.call_args.args[1]["$set"]["estado"],
            "utilizada",
        )

    def test_validador_solo_es_visible_en_el_tablero(self):
        with flask_app.test_request_context("/"):
            html = render_template(
                "admin.html",
                alumnos=[],
                recientes=[],
                demanda=[],
            )
        self.assertIn("Reservaciones recientes", html)
        self.assertIn("Cupos disponibles", html)
        self.assertIn("Demanda por producto", html)
        self.assertIn("data-install-app", html)

    def test_descargar_app_esta_en_navegacion_para_cualquier_usuario(self):
        with flask_app.test_request_context("/"):
            html = render_template("base.html")

        self.assertIn("Descargar app", html)
        self.assertIn("data-install-app", html)

    def test_tablero_muestra_cupos_y_demanda_agregada(self):
        producto_id = ObjectId()
        producto = {
            "_id": producto_id,
            "nombre": "Memoria",
            "categoria": "Componentes",
            "estado": "Disponible",
            "precio_centavos": 100,
            "existencias": 6,
            "reservadas": 2,
        }
        with patch("app.inicializar_base_datos"), patch(
            "app.liberar_reservas_vencidas"
        ), patch("app.usuarios.find_one", return_value=self.admin), patch(
            "app.alumnos.find"
        ) as productos, patch(
            "app.reservas.aggregate",
            return_value=[{"_id": producto_id, "unidades": 5}],
        ), patch(
            "app.reservas.find"
        ) as movimientos:
            productos.return_value.sort.return_value = [producto]
            movimientos.return_value.sort.return_value.limit.return_value = []
            with flask_app.test_client() as cliente_prueba:
                with cliente_prueba.session_transaction() as sesion_prueba:
                    sesion_prueba["usuario_id"] = str(self.admin["_id"])
                respuesta = cliente_prueba.get("/admin")

        self.assertEqual(respuesta.status_code, 200)
        self.assertIn(b"4/6", respuesta.data)
        self.assertIn(b"5 unidad(es)", respuesta.data)
        self.assertIn(b"Memoria", respuesta.data)

    def test_validador_rechaza_un_folio_que_no_es_texto(self):
        with patch("app.inicializar_base_datos"), patch(
            "app.liberar_reservas_vencidas"
        ), patch("app.usuarios.find_one", return_value=self.admin):
            with flask_app.test_client() as cliente_prueba:
                with cliente_prueba.session_transaction() as sesion_prueba:
                    sesion_prueba["usuario_id"] = str(self.admin["_id"])
                respuesta = cliente_prueba.post(
                    "/api/admin/reservas/validar",
                    json={"folio": 123},
                )
        self.assertEqual(respuesta.status_code, 400)

    def test_manifest_y_service_worker_estan_disponibles(self):
        cliente_prueba = flask_app.test_client()
        manifest = cliente_prueba.get("/static/manifest.webmanifest")
        worker = cliente_prueba.get("/service-worker.js")
        self.assertEqual(manifest.status_code, 200)
        self.assertIn(b"standalone", manifest.data)
        self.assertEqual(worker.status_code, 200)
        self.assertEqual(worker.headers["Service-Worker-Allowed"], "/")
        manifest.close()
        worker.close()

    def test_reservas_anteriores_reciben_folio_y_datos_para_tablero(self):
        reserva = {
            "_id": ObjectId(),
            "reserva_id": "c" * 32,
            "producto_id": ObjectId(),
            "cantidad": 1,
            "creada_en": datetime.now(timezone.utc),
        }
        with patch("app.reservas.find", return_value=[reserva]), patch(
            "app.usuarios.find_one",
            return_value={"_id": ObjectId(), "nombre": "Ana"},
        ), patch(
            "app.alumnos.find_one",
            return_value={"nombre": "Memoria"},
        ), patch("app.reservas.update_one") as actualizar:
            migrar_reservas_existentes()

        actualizacion = actualizar.call_args.args[1]["$set"]
        self.assertTrue(actualizacion["folio"].startswith("ET-"))
        self.assertEqual(actualizacion["visitante"], "Ana")
        self.assertEqual(actualizacion["producto"], "Memoria")

    def test_cancelacion_conserva_el_movimiento(self):
        reserva = {
            "_id": ObjectId(),
            "reserva_id": self.admin["reserva_id"],
            "producto_id": ObjectId(),
            "cantidad": 1,
            "estado": "activa",
            "vence_en": datetime.now(timezone.utc) + timedelta(minutes=2),
        }
        with patch("app.inicializar_base_datos"), patch(
            "app.liberar_reservas_vencidas"
        ), patch("app.usuarios.find_one", return_value=self.admin), patch(
            "app.reservas.find_one", return_value=reserva
        ), patch(
            "app.alumnos.update_one",
            return_value=SimpleNamespace(modified_count=1),
        ), patch(
            "app.reservas.update_one",
            return_value=SimpleNamespace(modified_count=1),
        ) as actualizar, patch(
            "app.ejecutar_transaccion",
            side_effect=lambda operacion: operacion(None),
        ):
            with flask_app.test_client() as cliente_prueba:
                with cliente_prueba.session_transaction() as sesion_prueba:
                    sesion_prueba["usuario_id"] = str(self.admin["_id"])
                    sesion_prueba["reserva_id"] = self.admin["reserva_id"]
                respuesta = cliente_prueba.post(
                    f"/api/reservas/{reserva['_id']}/cancelar"
                )

        self.assertEqual(respuesta.status_code, 204)
        self.assertEqual(
            actualizar.call_args.args[1]["$set"]["estado"],
            "cancelada",
        )


if __name__ == "__main__":
    unittest.main()
