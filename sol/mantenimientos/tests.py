from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import (
    AreaComun, Ciudad, Condominio, Edificio, HorarioAreaComun,
    Reservacion, Unidad, Usuario,
)
from notis.models import Notification
from .models import CierreAreaComun, ElementoMantenimiento, RegistroMantenimiento


class CierresYReservasPorFechaTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condominio = Condominio.objects.create(
            nombre="Condominio pruebas cierres", direccion="Calle de prueba 123", ciudad=ciudad,
        )
        cls.edificio = cls.condominio.edificios_set.first()
        cls.unidad = Unidad.objects.create(
            edificio=cls.edificio, piso=1, posicion=1, numero_unidad="101",
        )
        cls.area = AreaComun.objects.create(
            condominio=cls.condominio, nombre="Piscina pruebas", reservable=True,
            activo=True, capacidad=20,
        )

        def perfil(username, rol):
            auth = get_user_model().objects.create_user(
                username=username, email=f"{username}@example.test", password="pass-pruebas-123",
            )
            return auth, Usuario.objects.create(
                user=auth, condominio=cls.condominio, nombre=username,
                apellido="Pruebas", email=f"{username}@example.test", rol=rol,
            )

        cls.auth_residente, cls.residente = perfil("residente-cierres", Usuario.Rol.RESIDENTE)
        cls.auth_gestor, cls.gestor = perfil("gestor-cierres", Usuario.Rol.GESTOR)
        cls.auth_admin, cls.admin = perfil("admin-cierres", Usuario.Rol.ADMINISTRADOR)
        cls.unidad.dueno = cls.residente
        cls.unidad.save(update_fields=["dueno"])
        cls.elemento = ElementoMantenimiento.objects.create(
            condominio=cls.condominio, categoria="Piscina", nombre="Piscina pruebas",
        )

    def fecha_futura(self, dias_minimos=8):
        return timezone.localdate() + timedelta(days=dias_minimos)

    def datetime_reserva(self, fecha, hora=10):
        naive = datetime.combine(fecha, time(hour=hora))
        return timezone.make_aware(naive, timezone.get_current_timezone())

    def crear_reserva(self, fecha, usuario=None, unidad=None):
        inicio = self.datetime_reserva(fecha)
        return Reservacion.objects.create(
            tipo_reserva=Reservacion.Tipo.AREA_COMUN,
            usuario=usuario or self.residente,
            unidad=unidad or self.unidad,
            area_comun=self.area,
            fecha_reserva=inicio,
            fin_reserva=inicio + timedelta(hours=1),
            estado=Reservacion.Estado.APROBADO,
        )

    def post_cierre(self, fecha, actor, motivo="Mantención preventiva de prueba"):
        self.client.force_login(actor)
        return self.client.post(
            reverse("area_comun_cierre_crear", args=[self.area.pk]),
            {"fecha": fecha.isoformat(), "motivo": motivo},
        )

    def test_gestor_cierra_fecha_cancela_reserva_y_avisa_al_residente(self):
        fecha = self.fecha_futura()
        reserva = self.crear_reserva(fecha)
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.post_cierre(fecha, self.auth_gestor)

        self.assertEqual(respuesta.status_code, 302)
        cierre = CierreAreaComun.objects.get(area_comun=self.area, fecha=fecha, activo=True)
        reserva.refresh_from_db()
        self.assertEqual(reserva.estado, Reservacion.Estado.CANCELADO)
        self.assertEqual(reserva.motivo_cancelacion, cierre.motivo)
        aviso = Notification.objects.filter(recipient=self.auth_residente).latest("created_at")
        self.assertIn(cierre.motivo, aviso.message)

        self.client.force_login(self.auth_residente)
        historial = self.client.get(reverse("reservaciones_lista"), {"filtro": "historial"})
        self.assertEqual(historial.status_code, 200)
        self.assertContains(historial, cierre.motivo)

    def test_admin_puede_cerrar_fecha_y_residente_no_puede_administrar_cierres(self):
        fecha_admin = self.fecha_futura(9)
        respuesta = self.post_cierre(fecha_admin, self.auth_admin, "Trabajo de reparación")
        self.assertEqual(respuesta.status_code, 302)
        self.assertTrue(CierreAreaComun.objects.filter(area_comun=self.area, fecha=fecha_admin, activo=True).exists())

        fecha_residente = self.fecha_futura(10)
        respuesta = self.post_cierre(fecha_residente, self.auth_residente, "Cierre no autorizado")
        self.assertEqual(respuesta.status_code, 302)
        self.assertFalse(CierreAreaComun.objects.filter(area_comun=self.area, fecha=fecha_residente).exists())

    def test_residente_no_puede_reservar_un_dia_cerrado_y_recibe_error_amigable(self):
        fecha = self.fecha_futura()
        CierreAreaComun.objects.create(
            area_comun=self.area, fecha=fecha, motivo="Mantención de prueba",
        )
        HorarioAreaComun.objects.create(
            area_comun=self.area, dia_semana=fecha.weekday(),
            hora_inicio=time(9), hora_fin=time(13),
        )
        inicio = self.datetime_reserva(fecha)
        self.client.force_login(self.auth_residente)
        semana = self.client.get(reverse("reservacion_disponibilidad"), {
            "area_id": self.area.pk, "fecha": fecha.isoformat(),
        })
        self.assertEqual(semana.status_code, 200)
        self.assertEqual(semana.json()["cierres"], [{
            "fecha": fecha.isoformat(), "motivo": "Mantención de prueba",
        }])
        respuesta = self.client.post(reverse("reservacion_crear"), {
            "area_comun": str(self.area.pk), "unidad": str(self.unidad.pk),
            "fecha_reserva": inicio.isoformat(timespec="minutes"),
            "fin_reserva": (inicio + timedelta(hours=1)).isoformat(timespec="minutes"),
            "cantidad_personas": "2", "notas": "Prueba de cierre",
        })
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "El área común está cerrada para reservas")
        self.assertFalse(Reservacion.objects.filter(unidad=self.unidad, fecha_reserva__date=fecha).exists())

    def test_mantencion_programada_cierra_area_cancela_reservas_y_edicion_sincroniza(self):
        fecha_inicial = self.fecha_futura()
        fecha_nueva = self.fecha_futura(11)
        reserva_inicial = self.crear_reserva(fecha_inicial)
        inicio_nuevo = self.datetime_reserva(fecha_nueva)
        reserva_nueva = self.crear_reserva(fecha_nueva)
        self.client.force_login(self.auth_gestor)
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(reverse("mantenimientos:detalle", args=[self.elemento.pk]), {
                "fecha": fecha_inicial.isoformat(), "area_comun": str(self.area.pk),
                "tipo_mantenimiento": RegistroMantenimiento.TipoMantenimiento.PREVENTIVO,
                "estado": RegistroMantenimiento.Estado.PROGRAMADO,
                "descripcion": "Mantención preventiva de piscina",
                "proximo_mantenimiento": fecha_inicial.isoformat(),
                "tipo_documento": "otro",
            })
        self.assertEqual(respuesta.status_code, 302)
        registro = RegistroMantenimiento.objects.get(elemento=self.elemento)
        cierre = CierreAreaComun.objects.get(mantenimiento=registro)
        self.assertEqual(cierre.fecha, fecha_inicial)
        self.assertTrue(cierre.activo)
        reserva_inicial.refresh_from_db()
        self.assertEqual(reserva_inicial.estado, Reservacion.Estado.CANCELADO)

        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(reverse("mantenimientos:editar_registro", args=[registro.pk]), {
                "fecha": fecha_nueva.isoformat(), "area_comun": str(self.area.pk),
                "tipo_mantenimiento": RegistroMantenimiento.TipoMantenimiento.PREVENTIVO,
                "estado": RegistroMantenimiento.Estado.PROGRAMADO,
                "descripcion": "Mantención reprogramada",
                "proximo_mantenimiento": fecha_nueva.isoformat(),
            })
        self.assertEqual(respuesta.status_code, 302)
        cierre.refresh_from_db()
        reserva_nueva.refresh_from_db()
        self.assertEqual(cierre.fecha, fecha_nueva)
        self.assertEqual(reserva_nueva.estado, Reservacion.Estado.CANCELADO)

        respuesta = self.client.get(reverse("mantenimientos:detalle", args=[self.elemento.pk]))
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Cerrada para reservas")

        respuesta = self.client.post(reverse("mantenimientos:editar_registro", args=[registro.pk]), {
            "fecha": fecha_nueva.isoformat(), "area_comun": str(self.area.pk),
            "tipo_mantenimiento": RegistroMantenimiento.TipoMantenimiento.PREVENTIVO,
            "estado": RegistroMantenimiento.Estado.COMPLETADO,
            "descripcion": "Mantención terminada",
            "detalle_cierre": "Se terminó la limpieza y revisión.",
            "proximo_mantenimiento": "",
        })
        self.assertEqual(respuesta.status_code, 302)
        cierre.refresh_from_db()
        self.assertFalse(cierre.activo)

    def test_proxima_fecha_sin_area_no_cierra_ninguna_reserva(self):
        fecha = self.fecha_futura()
        registro = RegistroMantenimiento.objects.create(
            elemento=self.elemento,
            tipo_mantenimiento=RegistroMantenimiento.TipoMantenimiento.PREVENTIVO,
            fecha=timezone.localdate(),
            proximo_mantenimiento=fecha,
            descripcion="Servicio anterior",
            estado=RegistroMantenimiento.Estado.COMPLETADO,
            detalle_cierre="Servicio realizado",
        )
        self.assertFalse(CierreAreaComun.objects.filter(mantenimiento=registro).exists())
        self.assertFalse(CierreAreaComun.objects.filter(area_comun=self.area, fecha=fecha).exists())
