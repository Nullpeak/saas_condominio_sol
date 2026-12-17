"""Una cuenta desactivada que intenta entrar ve por qué no puede y qué hacer."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from core.models import Ciudad, Condominio, Usuario

CLAVE = "clave-segura-123"


class LoginCuentaDesactivadaTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condo = Condominio.objects.create(nombre="Los Robles", direccion="x", ciudad=ciudad, edificios=1)
        otro = Condominio.objects.create(nombre="Otro", direccion="y", ciudad=ciudad, edificios=1)

        def perfil(username, rol, condominio, **extra):
            u = get_user_model().objects.create_user(username, f"{username}@x.cl", CLAVE)
            return Usuario.objects.create(user=u, nombre=username.title(), apellido="Soto", email=f"{username}@x.cl",
                                          rol=rol, condominio=condominio, **extra)

        cls.admin = perfil("carolina", Usuario.Rol.ADMINISTRADOR, cls.condo, telefono="+56912345678")
        perfil("ajeno", Usuario.Rol.ADMINISTRADOR, otro)
        cls.residente = perfil("diego", Usuario.Rol.RESIDENTE, cls.condo, rut="7.654.321-6")

    def desactivar(self):
        # Igual que el botón "Desactivar" de Usuarios: perfil y cuenta de Django
        self.residente.activo = False
        self.residente.save()
        self.residente.user.is_active = False
        self.residente.user.save()

    def entrar(self, usuario="diego", clave=CLAVE):
        return self.client.post(reverse("login"), {"username": usuario, "password": clave})

    def test_cuenta_desactivada_con_clave_correcta_ve_el_aviso(self):
        self.desactivar()
        r = self.entrar()
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Tu cuenta ha sido desactivada")
        self.assertContains(r, "Para recuperar el acceso, contacta a la administración de tu condominio.")
        self.assertNotContains(r, "carolina@x.cl")                   # el aviso no muestra datos de contacto
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_tambien_funciona_entrando_con_rut(self):
        self.desactivar()
        self.assertContains(self.entrar(usuario="7.654.321-6"), "Tu cuenta ha sido desactivada")

    def test_con_clave_incorrecta_no_revela_que_esta_desactivada(self):
        self.desactivar()
        r = self.entrar(clave="otra-clave")
        self.assertContains(r, "Usuario o contraseña incorrectos")
        self.assertNotContains(r, "Tu cuenta ha sido desactivada")
        self.assertNotContains(r, "carolina@x.cl")

    def test_perfil_desactivado_con_usuario_django_activo(self):
        Usuario.objects.filter(pk=self.residente.pk).update(activo=False)
        r = self.entrar()
        self.assertContains(r, "Tu cuenta ha sido desactivada")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_cuenta_activa_entra_normal(self):
        r = self.entrar()
        self.assertRedirects(r, reverse("inicio"), fetch_redirect_response=False)
