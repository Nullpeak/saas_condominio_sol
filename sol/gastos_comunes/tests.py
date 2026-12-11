from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import Ciudad, Condominio, Unidad, Usuario
from .models import ItemGasto, Liquidacion, PagoOnline, PagoRegistrado, Periodo, WebpayConexion
from .services import saldos_acumulados
from .webpay import WebpayError, actualizar_estado_pago as actualizar_estado_webpay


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

    def test_residente_filtra_historial_por_unidad_periodo_y_estado(self):
        url = reverse("gastos_comunes:lista")
        respuesta_inicial = self.client.get(url)
        movimiento = respuesta_inicial.context["page_obj"][0]
        response = self.client.get(url, {
            "unidad": self.unidad_dos.pk,
            "anio": self.periodo_dos.anio,
            "mes": self.periodo_dos.mes,
            "estado": movimiento["estado"],
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 1)
        self.assertEqual(response.context["filtro_unidad"], str(self.unidad_dos.pk))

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

    def test_confirmacion_webpay_repetida_conserva_un_solo_pago_recibido(self):
        pago = PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos, usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY,
            orden_proveedor="GDC-PRUEBA-CONFIRMACION-IDEMPOTENTE",
            monto=Decimal("10000"), estado=PagoOnline.Estado.PENDIENTE,
        )
        confirmacion = {
            "status": "AUTHORIZED", "response_code": 0, "amount": 10000,
            "buy_order": pago.orden_proveedor, "authorization_code": "AUTH-REPETIDA",
        }

        actualizar_estado_webpay(pago, confirmacion)
        actualizar_estado_webpay(pago, confirmacion)

        self.assertEqual(PagoOnline.objects.filter(pk=pago.pk, estado=PagoOnline.Estado.APROBADO).count(), 1)
        self.assertEqual(PagoRegistrado.objects.filter(pago_online=pago).count(), 1)

    def test_saldo_solo_descontara_pagos_confirmados_o_recibidos(self):
        PagoOnline.objects.create(
            liquidacion=self.liquidacion_dos, usuario=self.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY, monto=Decimal("4000"),
            estado=PagoOnline.Estado.PENDIENTE,
        )
        saldo_pendiente = saldos_acumulados(self.condo_secundario, self.periodo_dos)
        self.assertEqual(saldo_pendiente[self.unidad_dos.pk], Decimal("10000"))

        PagoRegistrado.objects.create(
            liquidacion=self.liquidacion_dos, monto=Decimal("4000"),
            fecha=date(2026, 11, 20), metodo="Transferencia", registrado_por=self.residente,
        )
        saldo_con_pago_recibido = saldos_acumulados(self.condo_secundario, self.periodo_dos)
        self.assertEqual(saldo_con_pago_recibido[self.unidad_dos.pk], Decimal("6000"))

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


class BorradorGastosTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condominio = Condominio.objects.create(nombre="Borrador", direccion="Calle 1", ciudad=ciudad)
        usuario_auth = get_user_model().objects.create_user("admin_borrador", password="clave")
        cls.admin = Usuario.objects.create(
            user=usuario_auth, condominio=cls.condominio, nombre="Admin",
            apellido="Prueba", email="admin-borrador@example.test",
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        cls.periodo = Periodo.objects.create(
            condominio=cls.condominio, anio=2026, mes=12,
            vencimiento=date(2026, 12, 31), estado=Periodo.Estado.BORRADOR,
            creado_por=cls.admin,
        )

    def setUp(self):
        self.client.force_login(self.admin.user)
        self.url = reverse("gastos_comunes:detalle", args=[self.periodo.pk])

    def datos_gasto(self, **extra):
        return {
            "accion": "agregar_gasto", "concepto": "Mantención ascensor",
            "tipo": ItemGasto.Tipo.ORDINARIO, "alcance": ItemGasto.Alcance.CONDOMINIO,
            "monto": "1000", **extra,
        }

    def test_admin_puede_editar_y_eliminar_un_gasto_del_borrador(self):
        gasto = ItemGasto.objects.create(
            periodo=self.periodo, concepto="Monto incorrecto",
            tipo=ItemGasto.Tipo.ORDINARIO, alcance=ItemGasto.Alcance.CONDOMINIO,
            monto=Decimal("1000"),
        )

        pantalla_edicion = self.client.get(self.url, {"editar_gasto": gasto.pk})
        self.assertEqual(pantalla_edicion.status_code, 200)
        self.assertContains(pantalla_edicion, "Editando:")

        datos = self.datos_gasto(
            accion="guardar_gasto", gasto_id=str(gasto.pk),
            concepto="Mantención ascensor corregida", monto="1500",
        )
        respuesta = self.client.post(self.url, datos)
        self.assertEqual(respuesta.status_code, 302)
        gasto.refresh_from_db()
        self.assertEqual(gasto.concepto, "Mantención ascensor corregida")
        self.assertEqual(gasto.monto, Decimal("1500"))

        respuesta = self.client.post(self.url, {"accion": "eliminar_gasto", "gasto_id": gasto.pk})
        self.assertEqual(respuesta.status_code, 302)
        self.assertFalse(ItemGasto.objects.filter(pk=gasto.pk).exists())


class HistorialPagosTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condominio = Condominio.objects.create(
            nombre="Condominio Visible", direccion="Calle 1", ciudad=ciudad,
        )
        cls.condominio_ajeno = Condominio.objects.create(
            nombre="Condominio Restringido", direccion="Calle 2", ciudad=ciudad,
        )
        edificio = cls.condominio.edificios_set.first()
        edificio_ajeno = cls.condominio_ajeno.edificios_set.first()
        gestor_user = get_user_model().objects.create_user("gestor_historial", password="x")
        cls.gestor = Usuario.objects.create(
            user=gestor_user, condominio=cls.condominio, nombre="Gestor",
            apellido="Prueba", email="gestor-historial@example.test", rol=Usuario.Rol.GESTOR,
        )
        residente_user = get_user_model().objects.create_user("residente_historial", password="x")
        cls.residente = Usuario.objects.create(
            user=residente_user, condominio=cls.condominio, nombre="Ana",
            apellido="Residente", rut="12345678-5", email="ana-historial@example.test",
            rol=Usuario.Rol.RESIDENTE,
        )
        cls.unidad = Unidad.objects.create(
            edificio=edificio, piso=1, posicion=1, numero_unidad="1-101", dueno=cls.residente,
        )
        cls.unidad_ajena = Unidad.objects.create(
            edificio=edificio_ajeno, piso=1, posicion=1, numero_unidad="2-101",
        )
        cls.periodo_online = Periodo.objects.create(
            condominio=cls.condominio, anio=2026, mes=12,
            vencimiento=date(2026, 12, 31), estado=Periodo.Estado.PUBLICADO,
            creado_por=cls.gestor,
        )
        cls.periodo_manual = Periodo.objects.create(
            condominio=cls.condominio, anio=2025, mes=11,
            vencimiento=date(2025, 11, 30), estado=Periodo.Estado.PUBLICADO,
            creado_por=cls.gestor,
        )
        cls.periodo_ajeno = Periodo.objects.create(
            condominio=cls.condominio_ajeno, anio=2026, mes=12,
            vencimiento=date(2026, 12, 31), estado=Periodo.Estado.PUBLICADO,
            creado_por=cls.gestor,
        )
        liquidacion_online = Liquidacion.objects.create(
            periodo=cls.periodo_online, unidad=cls.unidad,
            alicuota_usada=Decimal("100"), total=Decimal("1500"),
        )
        liquidacion_manual = Liquidacion.objects.create(
            periodo=cls.periodo_manual, unidad=cls.unidad,
            alicuota_usada=Decimal("100"), total=Decimal("1200"),
        )
        liquidacion_ajena = Liquidacion.objects.create(
            periodo=cls.periodo_ajeno, unidad=cls.unidad_ajena,
            alicuota_usada=Decimal("100"), total=Decimal("900"),
        )
        cls.pago_online = PagoOnline.objects.create(
            liquidacion=liquidacion_online, usuario=cls.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY, orden_proveedor="HIST-ONLINE-1",
            token_webpay="historial-online-token", monto=Decimal("1500"),
            estado=PagoOnline.Estado.APROBADO, codigo_autorizacion="AUTH-001",
        )
        PagoRegistrado.objects.create(
            liquidacion=liquidacion_manual, monto=Decimal("1200"),
            fecha=date(2025, 11, 20), metodo="Transferencia", referencia="TR-001",
            registrado_por=cls.gestor,
        )
        cls.pago_ajeno = PagoOnline.objects.create(
            liquidacion=liquidacion_ajena, usuario=cls.residente,
            proveedor=PagoOnline.Proveedor.WEBPAY, orden_proveedor="HIST-AJENO-1",
            token_webpay="historial-ajeno-token", monto=Decimal("900"),
            estado=PagoOnline.Estado.APROBADO,
        )

    def test_gestor_filtra_historial_por_residente_periodo_y_estado(self):
        self.client.force_login(self.gestor.user)
        url = reverse("gastos_comunes:historial_pagos")
        response = self.client.get(url, {"q": "12345678-5", "anio": "2026", "estado": "aprobado"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 1)
        self.assertContains(response, "Condominio Visible")
        self.assertNotContains(response, "Condominio Restringido")
        self.assertContains(response, "AUTH-001")

    def test_historial_incluye_pago_manual_y_online_y_no_expone_otro_condominio(self):
        self.client.force_login(self.gestor.user)
        response = self.client.get(reverse("gastos_comunes:historial_pagos"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 2)
        self.assertContains(response, "AUTH-001")
        self.assertContains(response, "TR-001")
        self.assertNotContains(response, "Condominio Restringido")

    def test_residente_consulta_solo_pagos_de_sus_unidades(self):
        self.client.force_login(self.residente.user)
        response = self.client.get(reverse("gastos_comunes:historial_pagos"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 2)
        self.assertContains(response, "AUTH-001")
        self.assertContains(response, "TR-001")
        self.assertNotContains(response, "Condominio Restringido")

    def test_gestor_autorizado_puede_abrir_comprobante_y_otro_gestor_no(self):
        self.client.force_login(self.gestor.user)
        url = reverse(
            "gastos_comunes:pago_resultado",
            args=[self.pago_online.referencia_externa],
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pago aprobado")

        otro_user = get_user_model().objects.create_user("otro_gestor_historial", password="x")
        otro_gestor = Usuario.objects.create(
            user=otro_user, condominio=self.condominio_ajeno, nombre="Otro",
            apellido="Gestor", email="otro-gestor-historial@example.test", rol=Usuario.Rol.GESTOR,
        )
        self.client.force_login(otro_gestor.user)
        respuesta_sin_permiso = self.client.get(url)
        self.assertEqual(respuesta_sin_permiso.status_code, 403)

    def test_residente_no_puede_filtrar_una_unidad_ajena(self):
        self.client.force_login(self.residente.user)
        response = self.client.get(reverse("gastos_comunes:historial_pagos"), {
            "unidad": self.unidad_ajena.pk,
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 0)
