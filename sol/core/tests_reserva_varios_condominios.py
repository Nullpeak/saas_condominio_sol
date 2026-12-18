from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from core.models import AreaComun, Ciudad, Condominio, Unidad, Usuario


class ReservaAdministradorVariosCondominiosTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Arica")
        cls.sol = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad, edificios=1)
        cls.luna = Condominio.objects.create(nombre="Luna", direccion="y", ciudad=ciudad, edificios=1)
        for c in (cls.sol, cls.luna):
            Unidad.objects.create(edificio=c.edificios_set.first(), piso=1, posicion=1, numero_unidad="1-11")
            AreaComun.objects.create(condominio=c, nombre=f"Quincho {c.nombre}", reservable=True, activo=True)
        User = get_user_model()
        cls.admin = Usuario.objects.create(user=User.objects.create_user("adm", password="x-segura-123"), nombre="A", apellido="B",
                                           email="adm@x.cl", rol=Usuario.Rol.ADMINISTRADOR, condominio=cls.sol)
        cls.admin.condominios_administrados.add(cls.luna)
        # Administrador solo con condominios asignados (sin condominio principal)
        cls.asignado = Usuario.objects.create(user=User.objects.create_user("asig", password="x-segura-123"), nombre="C", apellido="D",
                                              email="asig@x.cl", rol=Usuario.Rol.ADMINISTRADOR)
        cls.asignado.condominios_administrados.add(cls.luna)

    def test_elige_condominio_y_unidades_identificadas(self):
        self.client.force_login(self.admin.user)
        r = self.client.get(reverse("reservacion_crear"))
        self.assertContains(r, 'id="rsCondominio"')
        self.assertEqual(r.context["condominio_inicial"], self.sol.pk)          # su condominio principal
        self.assertContains(r, "Luna · Edificio")                               # unidades con el condominio
        self.assertContains(r, 'data-condominio="%d"' % self.luna.pk)

    def test_area_preelegida_define_el_condominio(self):
        self.client.force_login(self.admin.user)
        area = AreaComun.objects.get(condominio=self.luna)
        r = self.client.get(reverse("reservacion_crear"), {"area": area.pk})
        self.assertEqual(r.context["condominio_inicial"], self.luna.pk)

    def test_un_solo_condominio_no_muestra_selector(self):
        self.client.force_login(self.asignado.user)
        r = self.client.get(reverse("reservacion_crear"))
        self.assertNotContains(r, 'id="rsCondominio"')

    def test_boton_nueva_reserva_sin_condominio_principal(self):
        self.client.force_login(self.asignado.user)
        self.assertContains(self.client.get(reverse("reservaciones_lista")), reverse("reservacion_crear"))
