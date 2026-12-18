from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from core.models import Ciudad, Condominio, Usuario


class PermisosCrearDesactivarCondominioTests(TestCase):
    """Crear, desactivar y reactivar condominios es solo del Super Administrador."""

    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condominio = Condominio.objects.create(nombre="Sol", direccion="X", ciudad=ciudad, edificios=1)
        User = get_user_model()
        cls.admin = Usuario.objects.create(user=User.objects.create_user("adm", password="x-segura-123"), nombre="A", apellido="B",
                                           email="adm@x.cl", rol=Usuario.Rol.ADMINISTRADOR, condominio=cls.condominio)
        cls.super = Usuario.objects.create(user=User.objects.create_user("su", password="x-segura-123"), nombre="S", apellido="U",
                                           email="su@x.cl", rol=Usuario.Rol.SUPER)

    def test_administrador_no_ve_ni_usa_crear(self):
        self.client.force_login(self.admin.user)
        lista = self.client.get(reverse("condominios_lista"))
        self.assertNotContains(lista, reverse("condominio_crear"))
        self.assertRedirects(self.client.get(reverse("condominio_crear")), reverse("condominios_lista"))
        self.client.post(reverse("condominio_crear"), {"nombre": "Nuevo", "direccion": "Y", "ciudad": "Santiago",
                                                         "edificios": "1", "numero_pisos": "2", "viviendas_por_piso": "1"})
        self.assertFalse(Condominio.objects.filter(nombre="Nuevo").exists())

    def test_administrador_no_puede_desactivar(self):
        self.client.force_login(self.admin.user)
        url = reverse("condominio_cambiar_estado", args=[self.condominio.pk])
        self.assertNotContains(self.client.get(reverse("condominios_lista")), url)
        self.client.post(url)
        self.condominio.refresh_from_db()
        self.assertTrue(self.condominio.activo)

    def test_administrador_no_desactiva_desde_editar(self):
        self.client.force_login(self.admin.user)
        url = reverse("condominio_editar", args=[self.condominio.pk])
        self.assertNotContains(self.client.get(url), 'name="activo"')
        # Aunque se mande el formulario sin el interruptor (o manipulado), el estado no cambia
        self.client.post(url, {"nombre": "Sol", "direccion": "X", "ciudad": self.condominio.ciudad_id, "edificios": "1"})
        self.condominio.refresh_from_db()
        self.assertTrue(self.condominio.activo)

    def test_super_administrador_puede_todo(self):
        self.client.force_login(self.super.user)
        lista = self.client.get(reverse("condominios_lista"))
        self.assertContains(lista, reverse("condominio_crear"))
        self.assertContains(lista, reverse("condominio_cambiar_estado", args=[self.condominio.pk]))
        self.assertContains(self.client.get(reverse("condominio_editar", args=[self.condominio.pk])), 'name="activo"')
        self.client.post(reverse("condominio_cambiar_estado", args=[self.condominio.pk]))
        self.condominio.refresh_from_db()
        self.assertFalse(self.condominio.activo)
