import unittest
from unittest.mock import patch

from bson import ObjectId
from flask import render_template
from werkzeug.exceptions import BadRequest
from werkzeug.security import generate_password_hash

from app import app as flask_app
from app import (
    es_ruta_local,
    formatear_precio,
    inicializar_base_datos,
    leer_datos_registro,
    leer_formulario,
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


if __name__ == "__main__":
    unittest.main()
