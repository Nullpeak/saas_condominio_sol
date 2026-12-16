"""Reglas de uso de las áreas comunes (RF-043, RF-044 y RF-045)."""
from datetime import time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from core.models import AreaComun, Ciudad, Condominio, HorarioAreaComun, Usuario
from core.views import resumir_horarios

REGLAS = "Dejar el quincho limpio.\n- Prohibido el ingreso de mascotas.\n\n• Música hasta las 22:00."


class ReglasAreasComunesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condo = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad, edificios=1)
        cls.otro = Condominio.objects.create(nombre="Luna", direccion="y", ciudad=ciudad, edificios=1)
        ed = cls.condo.edificios_set.get()
        ed.numero_pisos, ed.viviendas_por_piso = 2, 1
        ed.save()

        def perfil(nombre, rol, condominio):
            u = get_user_model().objects.create_user(nombre, password="clave-segura-123")
            return Usuario.objects.create(user=u, nombre=nombre, apellido="T", email=f"{nombre}@x.cl", rol=rol, condominio=condominio)

        cls.admin = perfil("admin", Usuario.Rol.ADMINISTRADOR, cls.condo)
        cls.residente = perfil("resi", Usuario.Rol.RESIDENTE, cls.condo)
        cls.ajeno = perfil("ajeno", Usuario.Rol.RESIDENTE, cls.otro)
        unidad = ed.unidades.first(); unidad.dueno = cls.residente; unidad.save()
        cls.quincho = AreaComun.objects.create(condominio=cls.condo, nombre="Quincho", reservable=True, capacidad=20)
        for dia in range(7):
            HorarioAreaComun.objects.create(area_comun=cls.quincho, dia_semana=dia, hora_inicio=time(12), hora_fin=time(23))
        AreaComun.objects.create(condominio=cls.otro, nombre="Piscina Luna", reglas="Regla secreta de Luna")

    def datos_area(self, **extra):
        datos = {"nombre": "Quincho", "descripcion": "Con parrilla", "capacidad": "20", "reservable": "on",
                 "requiere_reserva": "on", "reglas": REGLAS}
        datos.update(extra)
        return datos

    def test_crear_area_con_reglas(self):
        self.client.force_login(self.admin.user)
        self.client.post(reverse("area_comun_crear", args=[self.condo.pk]), self.datos_area(nombre="Sala de eventos"))
        area = AreaComun.objects.get(nombre="Sala de eventos")
        self.assertEqual(area.lista_reglas, ["Dejar el quincho limpio.", "Prohibido el ingreso de mascotas.", "Música hasta las 22:00."])

    def test_editar_reglas(self):
        self.client.force_login(self.admin.user)
        r = self.client.get(reverse("area_comun_editar", args=[self.quincho.pk]))
        self.assertContains(r, 'name="reglas"')
        self.client.post(reverse("area_comun_editar", args=[self.quincho.pk]), self.datos_area(reglas="Solo adultos."))
        self.quincho.refresh_from_db()
        self.assertEqual(self.quincho.reglas, "Solo adultos.")

    def test_reglas_demasiado_largas(self):
        self.client.force_login(self.admin.user)
        r = self.client.post(reverse("area_comun_editar", args=[self.quincho.pk]), self.datos_area(reglas="x" * 5001))
        self.assertContains(r, "5.000 caracteres")

    def test_residente_ve_reglas_y_horario_en_la_informacion(self):
        AreaComun.objects.filter(pk=self.quincho.pk).update(reglas=REGLAS)
        self.client.force_login(self.residente.user)
        r = self.client.get(reverse("areas_comunes_info"))
        self.assertContains(r, "Prohibido el ingreso de mascotas.")
        self.assertContains(r, "Lunes a domingo · 12:00 a 23:00")
        self.assertContains(r, f"?area={self.quincho.pk}")              # botón Reservar
        self.assertNotContains(r, "Regla secreta de Luna")              # otro condominio
        r = self.client.get(reverse("areas_comunes_info") + f"?condominio={self.otro.pk}")
        self.assertNotContains(r, "Regla secreta de Luna")              # no puede elegir uno ajeno

    def test_reglas_llegan_al_formulario_de_reserva(self):
        AreaComun.objects.filter(pk=self.quincho.pk).update(reglas=REGLAS)
        self.client.force_login(self.residente.user)
        r = self.client.get(reverse("reservacion_disponibilidad") + f"?area_id={self.quincho.pk}")
        self.assertEqual(r.json()["reglas"]["reglas_uso"][1], "Prohibido el ingreso de mascotas.")

    def test_resumen_de_horarios(self):
        h = lambda d, a, b: HorarioAreaComun(dia_semana=d, hora_inicio=time(a), hora_fin=time(b))
        self.assertEqual(resumir_horarios([h(0, 9, 18), h(1, 9, 18), h(2, 9, 18), h(5, 10, 14), h(6, 10, 14)]),
                         ["Lunes a miércoles · 09:00 a 18:00", "Sábado y domingo · 10:00 a 14:00"])
