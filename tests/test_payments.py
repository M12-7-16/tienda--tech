import unittest
from unittest.mock import patch

from app import (
    app,
    crear_orden_paypal,
    formatear_precio,
    precio_a_centavos,
    validar_captura_paypal,
)


class PrecioTests(unittest.TestCase):
    def test_convierte_pesos_a_centavos_sin_float(self):
        self.assertEqual(precio_a_centavos("249.90"), 24990)
        self.assertEqual(formatear_precio(24990), "249.90")

    def test_rechaza_precio_con_mas_de_dos_decimales(self):
        with self.assertRaises(ValueError):
            precio_a_centavos("12.345")


class CapturaPayPalTests(unittest.TestCase):
    def setUp(self):
        self.pedido = {
            "_id": "pedido-local",
            "paypal_order_id": "orden-paypal",
            "total_centavos": 24990,
            "moneda": "MXN",
        }
        self.respuesta = {
            "id": "orden-paypal",
            "purchase_units": [{
                "custom_id": "pedido-local",
                "payments": {
                    "captures": [{
                        "id": "captura-paypal",
                        "status": "COMPLETED",
                        "amount": {
                            "currency_code": "MXN",
                            "value": "249.90",
                        },
                    }]
                },
            }],
        }

    def test_acepta_solo_captura_completada_del_importe_esperado(self):
        self.assertEqual(
            validar_captura_paypal(self.respuesta, self.pedido),
            "captura-paypal",
        )

    def test_rechaza_importe_o_moneda_distintos(self):
        self.respuesta["purchase_units"][0]["payments"]["captures"][0][
            "amount"
        ]["value"] = "249.89"
        self.assertIsNone(validar_captura_paypal(self.respuesta, self.pedido))

        self.respuesta["purchase_units"][0]["payments"]["captures"][0][
            "amount"
        ]["value"] = "249.90"
        self.respuesta["purchase_units"][0]["payments"]["captures"][0][
            "amount"
        ]["currency_code"] = "USD"
        self.assertIsNone(validar_captura_paypal(self.respuesta, self.pedido))

    def test_rechaza_una_captura_que_no_esta_completada(self):
        self.respuesta["purchase_units"][0]["payments"]["captures"][0][
            "status"
        ] = "PENDING"
        self.assertIsNone(validar_captura_paypal(self.respuesta, self.pedido))

    def test_crea_la_orden_con_el_importe_mxn_del_servidor(self):
        respuesta = {
            "id": "orden-paypal",
            "status": "CREATED",
            "links": [{"rel": "approve", "href": "https://paypal.test/approve"}],
        }
        pedido = {
            "_id": "pedido-local",
            "producto": "Memoria RAM",
            "total_centavos": 24990,
            "cancel_key": "cancel-token",
            "return_key": "return-token",
        }
        with app.test_request_context("/"):
            with patch("app.paypal_api", return_value=respuesta) as api:
                order_id, approval_url = crear_orden_paypal(pedido)

        payload = api.call_args.args[2]
        self.assertEqual(order_id, "orden-paypal")
        self.assertEqual(approval_url, "https://paypal.test/approve")
        self.assertEqual(
            payload["purchase_units"][0]["amount"],
            {"currency_code": "MXN", "value": "249.90"},
        )
        self.assertEqual(payload["purchase_units"][0]["custom_id"], "pedido-local")


if __name__ == "__main__":
    unittest.main()
