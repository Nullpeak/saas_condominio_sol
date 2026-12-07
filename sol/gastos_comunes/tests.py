from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import Ciudad, Condominio, Unidad, Usuario
from .models import Liquidacion, PagoOnline, Periodo, WebpayConexion
from .webpay import WebpayError


class AccesoResidenteMultiCondominioTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condo_principal = Condominio.objects.create(
            nombre="Condominio Uno", direccion="Calle 1", ciudad=ciudad,
        )
        cls.condo_secundario = Condominio.objects.create(
            nombre="Condominio Dos", direccion="Calle 2", ciudad=ciudad,
        )
        cls.condo_ajeno = Condominio.objects.create(
            nombre="Condominio Ajeno", direccion="Calle 3", ciudad=ciudad,
        )
        user = get_user_model().objects.create_user(
            username="residente_multi", password="Clave-segura-123",
        )
        cls.residente = Usuario.objects.create(
            user=user, condominio=cls.condo_principal, nombre="Residente",
            apellido="Prueba", email="residente-multi@example.test",
            rol=Usuario.Rol.RESIDENTE,
        )
        edificio_uno = cls.condo_principal.edificios_set.first()
        edificio_dos = cls.condo_secundario.edificios_set.first()
        cls.unidad_uno = Unidad.objects.create(
            edificio=edificio_uno, piso=1, posicion=1,
            numero_unidad="1-101", dueno=cls.residente,
        )
        cls.unidad_dos = Unidad.objects.create(
            edificio=edificio_dos, piso=1, posicion=1,
            numero_unidad="2-101", dueno=cls.residente,
        )
        cls.periodo_dos = Periodo.objects.create(
            condominio=cls.condo_secundario, anio=2026, mes=11,
            vencimiento=date(2026, 11, 30), estado=Periodo.Estado.PUBLICADO,
            creado_por=cls.residente,
        )
        cls.liquidacion_dos = Liquidacion.objects.create(
            periodo=cls.periodo_dos, unidad=cls.unidad_dos,
            alicuota_usada=Decimal("50.000000"),
            total_ordinario=Decimal("10000"), total=Decimal("10000"),
        )
        cls.periodo_ajeno = Periodo.objects.create(
            condominio=cls.condo_ajeno, anio=2026, mes=11,
            vencimiento=date(2026, 11, 30), estado=Periodo.Estado.PUBLICADO,
            creado_por=cls.residente,
        )

    def setUp(self):
        self.client.force_login(self.residente.user)

    def test_residente_abre_detalle_del_condominio_de_su_segunda_unidad(self):
        response = self.client.get(
            reverse("gastos_comunes:detalle", args=[self.periodo_dos.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Condominio Dos")
        self.assertContains(response, "Unidad 2-101")

    def test_residente_no_abre_detalle_de_condominio_sin_unidades_asignadas(self):
        response = self.client.get(
            reverse("gastos_comunes:detalle", args=[self.periodo_ajeno.pk])
        )

        self.assertRedirects(response, reverse("gastos_comunes:lista"))

    def test_residente_puede_iniciar_pago_de_unidad_del_segundo_condominio(self):
        WebpayConexion.objects.create(
            condominio=self.condo_secundario,
            codigo_comercio="597055555532",
            api_key_cifrada="valor-cifrado-de-prueba",
            modo_prueba=True,
            configurado_por=self.residente,
        )
        with override_settings(SITIO_URL="https://comunidad.example.test"), patch(
            "gastos_comunes.views.crear_transaccion_webpay",
            return_value=("token-simulado", "https://webpay.example.test/pagar"),
        ):
            response = self.client.post(
                reverse("gastos_comunes:pago_iniciar", args=[self.liquidacion_dos.pk])
            )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "gastos_comunes/webpay_redirect.html")
        pago = PagoOnline.objects.get(liquidacion=self.liquidacion_dos)
        self.assertEqual(pago.usuario, self.residente)
        self.assertEqual(pago.monto, Decimal("10000"))
        self.assertEqual(pago.token_webpay, "token-simulado")

    def test_segundo_intento_no_reabre_el_checkout_webpay_activo(self):
        WebpayConexion.objects.create(
            condominio=self.condo_secundario,
            codigo_comercio="597055555532",
            api_key_cifrada="valor-cifrado-de-prueba",
            modo_prueba=True,
            configurado_por=self.residente,
        )
        pago_abierto = PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos,
            usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            orden_proveedor="GDC-PRUEBA-ACTIVO-01",
            token_webpay="token-activo-prueba",
            url_pago="https://webpay.example.test/pagar",
            monto=Decimal("10000"),
            estado=PagoOnline.Estado.PENDIENTE,
        )
        estado_inicializado = {
            "status": "INITIALIZED",
            "response_code": None,
            "amount": 10000,
            "buy_order": pago_abierto.orden_proveedor,
        }

        with patch(
            "gastos_comunes.views.consultar_webpay", return_value=estado_inicializado,
        ), patch("gastos_comunes.views.crear_transaccion_webpay") as crear, patch(
            "gastos_comunes.views.confirmar_webpay",
        ) as confirmar:
            response = self.client.post(
                reverse("gastos_comunes:pago_iniciar", args=[self.liquidacion_dos.pk])
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("gastos_comunes:pago_resultado", args=[pago_abierto.referencia_externa]),
        )
        self.assertEqual(PagoOnline.objects.filter(liquidacion=self.liquidacion_dos).count(), 1)
        crear.assert_not_called()
        confirmar.assert_not_called()

    def test_base_de_datos_no_permite_dos_intentos_abiertos_en_la_misma_liquidacion(self):
        PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos,
            usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            monto=Decimal("10000"),
            estado=PagoOnline.Estado.PENDIENTE,
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PagoOnline.objects.create(
                    liquidacion=self.liquidacion_dos,
                    usuario=self.residente,
                    proveedor=PagoOnline.Proveedor.WEBPAY,
                    monto=Decimal("10000"),
                    estado=PagoOnline.Estado.CREADO,
                )

        intento = PagoOnline.objects.get(liquidacion=self.liquidacion_dos)
        intento.estado = PagoOnline.Estado.RECHAZADO
        intento.save(update_fields=["estado"])
        PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos,
            usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            monto=Decimal("10000"),
            estado=PagoOnline.Estado.CREADO,
        )
        self.assertEqual(PagoOnline.objects.filter(liquidacion=self.liquidacion_dos).count(), 2)

    def test_actualizar_estado_libera_reintento_al_vencer_webpay(self):
        conexion = WebpayConexion.objects.create(
            condominio=self.condo_secundario,
            codigo_comercio="597055555532",
            api_key_cifrada="valor-cifrado-de-prueba",
            modo_prueba=True,
            configurado_por=self.residente,
        )
        anterior = PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos,
            usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            orden_proveedor="GDC-PRUEBA-EXPIRACION-ESTADO",
            token_webpay="token-expirado-estado",
            url_pago="https://webpay.example.test/pagar",
            monto=Decimal("10000"),
            estado=PagoOnline.Estado.PENDIENTE,
        )
        PagoOnline.objects.filter(pk=anterior.pk).update(
            creado=timezone.now() - timedelta(minutes=11),
        )
        estado_inicializado = {
            "status": "INITIALIZED",
            "response_code": None,
            "amount": 10000,
            "buy_order": anterior.orden_proveedor,
        }

        with patch(
            "gastos_comunes.views.consultar_webpay", return_value=estado_inicializado,
        ), patch(
            "gastos_comunes.views.crear_transaccion_webpay",
            return_value=("token-reintento-estado", "https://webpay.example.test/reintento"),
        ):
            estado_response = self.client.get(
                reverse("gastos_comunes:pago_resultado", args=[anterior.referencia_externa])
            )
            anterior.refresh_from_db()
            self.assertEqual(anterior.estado, PagoOnline.Estado.CANCELADO)
            self.assertContains(estado_response, "Webpay confirmó que el formulario venció")
            self.assertContains(estado_response, "Volver a intentar pago")

            reintento_response = self.client.post(
                reverse("gastos_comunes:pago_iniciar", args=[self.liquidacion_dos.pk])
            )

        self.assertEqual(reintento_response.status_code, 200)
        self.assertTemplateUsed(reintento_response, "gastos_comunes/webpay_redirect.html")
        nuevo = PagoOnline.objects.exclude(pk=anterior.pk).get(liquidacion=self.liquidacion_dos)
        self.assertEqual(nuevo.estado, PagoOnline.Estado.PENDIENTE)
        self.assertEqual(nuevo.token_webpay, "token-reintento-estado")

    def test_fallo_al_consultar_webpay_se_informa_y_conserva_estado_pendiente(self):
        WebpayConexion.objects.create(
            condominio=self.condo_secundario,
            codigo_comercio="597055555532",
            api_key_cifrada="valor-cifrado-de-prueba",
            modo_prueba=True,
            configurado_por=self.residente,
        )
        pago = PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos,
            usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            orden_proveedor="GDC-PRUEBA-001",
            token_webpay="token-pendiente-prueba",
            monto=Decimal("10000"),
            estado=PagoOnline.Estado.PENDIENTE,
        )

        with patch(
            "gastos_comunes.views.consultar_webpay",
            side_effect=WebpayError("servicio temporalmente inaccesible"),
        ):
            response = self.client.get(
                reverse("gastos_comunes:pago_resultado", args=[pago.referencia_externa])
            )

        pago.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "problema de conexión")
        self.assertContains(response, "no vuelvas a pagar todavía")
        self.assertEqual(pago.estado, PagoOnline.Estado.PENDIENTE)

    def test_intento_rechazado_se_cierra_y_permite_crear_uno_nuevo(self):
        WebpayConexion.objects.create(
            condominio=self.condo_secundario,
            codigo_comercio="597055555532",
            api_key_cifrada="valor-cifrado-de-prueba",
            modo_prueba=True,
            configurado_por=self.residente,
        )
        anterior = PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos,
            usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            orden_proveedor="GDC-PRUEBA-REINTENTO-01",
            token_webpay="token-rechazado-prueba",
            url_pago="https://webpay.example.test/pagar",
            monto=Decimal("10000"),
            estado=PagoOnline.Estado.PENDIENTE,
        )
        estado_rechazado = {
            "status": "FAILED",
            "response_code": -1,
            "amount": 10000,
            "buy_order": anterior.orden_proveedor,
        }

        with override_settings(SITIO_URL="https://comunidad.example.test"), patch(
            "gastos_comunes.views.consultar_webpay", return_value=estado_rechazado,
        ), patch(
            "gastos_comunes.views.crear_transaccion_webpay",
            return_value=("token-nuevo", "https://webpay.example.test/nuevo"),
        ) as crear:
            response = self.client.post(
                reverse("gastos_comunes:pago_iniciar", args=[self.liquidacion_dos.pk])
            )

        anterior.refresh_from_db()
        nuevo = PagoOnline.objects.exclude(pk=anterior.pk).get(liquidacion=self.liquidacion_dos)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(anterior.estado, PagoOnline.Estado.RECHAZADO)
        self.assertEqual(nuevo.estado, PagoOnline.Estado.PENDIENTE)
        self.assertEqual(nuevo.token_webpay, "token-nuevo")
        crear.assert_called_once()

    def test_si_transbank_no_responde_no_se_crea_un_segundo_cobro(self):
        WebpayConexion.objects.create(
            condominio=self.condo_secundario,
            codigo_comercio="597055555532",
            api_key_cifrada="valor-cifrado-de-prueba",
            modo_prueba=True,
            configurado_por=self.residente,
        )
        PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos,
            usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            orden_proveedor="GDC-PRUEBA-SIN-RED",
            token_webpay="token-sin-consulta",
            url_pago="https://webpay.example.test/pagar",
            monto=Decimal("10000"),
            estado=PagoOnline.Estado.PENDIENTE,
        )

        with patch(
            "gastos_comunes.views.consultar_webpay",
            side_effect=WebpayError("no hay conexión"),
        ), patch("gastos_comunes.views.crear_transaccion_webpay") as crear:
            response = self.client.post(
                reverse("gastos_comunes:pago_iniciar", args=[self.liquidacion_dos.pk])
            )

        self.assertRedirects(response, reverse("gastos_comunes:detalle", args=[self.periodo_dos.pk]))
        self.assertEqual(PagoOnline.objects.filter(liquidacion=self.liquidacion_dos).count(), 1)
        crear.assert_not_called()

    def test_checkout_inicializado_expirado_se_cierra_antes_del_reintento(self):
        WebpayConexion.objects.create(
            condominio=self.condo_secundario,
            codigo_comercio="597055555532",
            api_key_cifrada="valor-cifrado-de-prueba",
            modo_prueba=True,
            configurado_por=self.residente,
        )
        anterior = PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos,
            usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            orden_proveedor="GDC-PRUEBA-EXPIRADO",
            token_webpay="token-expirado-prueba",
            url_pago="https://webpay.example.test/pagar",
            monto=Decimal("10000"),
            estado=PagoOnline.Estado.PENDIENTE,
        )
        PagoOnline.objects.filter(pk=anterior.pk).update(
            creado=timezone.now() - timedelta(minutes=11),
        )
        estado_inicializado = {
            "status": "INITIALIZED",
            "response_code": None,
            "amount": 10000,
            "buy_order": anterior.orden_proveedor,
        }

        with override_settings(SITIO_URL="https://comunidad.example.test"), patch(
            "gastos_comunes.views.consultar_webpay", return_value=estado_inicializado,
        ), patch(
            "gastos_comunes.views.crear_transaccion_webpay",
            return_value=("token-reintento", "https://webpay.example.test/reintento"),
        ):
            response = self.client.post(
                reverse("gastos_comunes:pago_iniciar", args=[self.liquidacion_dos.pk])
            )

        anterior.refresh_from_db()
        nuevo = PagoOnline.objects.exclude(pk=anterior.pk).get(liquidacion=self.liquidacion_dos)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(anterior.estado, PagoOnline.Estado.CANCELADO)
        self.assertEqual(anterior.detalle_estado, "webpay_checkout_expired")
        self.assertEqual(nuevo.token_webpay, "token-reintento")
