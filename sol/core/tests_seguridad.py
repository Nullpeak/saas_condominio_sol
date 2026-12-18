"""Pruebas de seguridad: la app debe resistir inyección SQL, inyección de código y XSS.

No son un ataque: envían cargas maliciosas típicas contra los endpoints propios y
comprueban que la aplicación las trata como texto inerte. Django parametriza las
consultas del ORM y autoescapa las plantillas; estas pruebas dejan constancia de que
seguirá siendo así aunque alguien cambie una vista.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from anuncios.models import AnuncioOficial
from core.models import Ciudad, Condominio, Unidad, Usuario

# Cargas clásicas de inyección SQL: si una consulta se armara concatenando texto,
# alguna de estas borraría datos, saltaría el login o devolvería filas de más.
PAYLOADS_SQL = [
    "' OR '1'='1",
    "'; DROP TABLE usuario;--",
    "' OR 1=1--",
    "1); DELETE FROM core_condominio;--",
    "admin'--",
    "' UNION SELECT email, password FROM auth_user--",
    "%' OR '1'='1",
]
# Inyección de código / plantilla / comandos.
PAYLOADS_CODIGO = [
    "{{ 7*7 }}",
    "${7*7}",
    "<%= 7*7 %>",
    "__import__('os').system('echo hola')",
    "$(rm -rf /)",
    "; cat /etc/passwd",
]
PAYLOADS_XSS = [
    "<script>alert('xss')</script>",
    "<img src=x onerror=alert(1)>",
    "\"><svg/onload=alert(1)>",
]


class InyeccionSQLTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Arica")
        cls.condo = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad, edificios=1)
        User = get_user_model()
        cls.admin = Usuario.objects.create(
            user=User.objects.create_user("admin", password="Clave-segura-123"),
            nombre="A", apellido="B", email="admin@x.cl",
            rol=Usuario.Rol.ADMINISTRADOR, condominio=cls.condo,
        )
        unidad = Unidad.objects.create(edificio=cls.condo.edificios_set.first(), piso=1, posicion=1, numero_unidad="1-11")
        res_user = User.objects.create_user("residente", password="Clave-segura-123")
        cls.residente = Usuario.objects.create(
            user=res_user, nombre="R", apellido="S", email="residente@x.cl",
            rol=Usuario.Rol.RESIDENTE, condominio=cls.condo,
        )
        unidad.dueno = cls.residente
        unidad.save(update_fields=["dueno"])
        AnuncioOficial.objects.create(condominio=cls.condo, autor=cls.admin, titulo="Aviso real", descripcion="texto")

    def test_login_no_cede_ante_inyeccion_sql(self):
        """Ninguna carga en el usuario debe iniciar sesión ni provocar un error de servidor."""
        url = reverse("login")
        for carga in PAYLOADS_SQL:
            respuesta = self.client.post(url, {"username": carga, "password": carga})
            self.assertIn(respuesta.status_code, (200, 302))
            # No debe quedar autenticado
            self.assertNotIn("_auth_user_id", self.client.session)

    def test_busquedas_resisten_inyeccion_y_no_borran_datos(self):
        """Las búsquedas con cargas SQL devuelven 200 y, sobre todo, los datos siguen ahí."""
        self.client.force_login(self.admin.user)
        condominios_antes = Condominio.objects.count()
        usuarios_antes = Usuario.objects.count()
        anuncios_antes = AnuncioOficial.objects.count()
        urls = [
            reverse("mantenimientos:lista"),
            reverse("anuncios:lista"),
            reverse("historial_administrativo"),
        ]
        for url in urls:
            for carga in PAYLOADS_SQL + PAYLOADS_CODIGO:
                respuesta = self.client.get(url, {"q": carga})
                self.assertEqual(respuesta.status_code, 200, f"{url} con {carga!r} devolvió {respuesta.status_code}")
        # Las tablas siguen intactas: ninguna carga ejecutó un DROP/DELETE
        self.assertEqual(Condominio.objects.count(), condominios_antes)
        self.assertEqual(Usuario.objects.count(), usuarios_antes)
        self.assertEqual(AnuncioOficial.objects.count(), anuncios_antes)

    def test_filtros_numericos_rechazan_texto_malicioso(self):
        """Un filtro numérico manipulado no debe tumbar la página ni colar un OR 1=1."""
        self.client.force_login(self.admin.user)
        for valor in ["1 OR 1=1", "1); DROP TABLE unidad;--", "abc", "' OR ''='"]:
            respuesta = self.client.get(reverse("mantenimientos:lista"), {"condominio": valor})
            self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(Unidad.objects.exists())

    def test_la_busqueda_sigue_filtrando_bien(self):
        """Prueba de control: la búsqueda funciona de verdad, no 'pasa' ignorando el término."""
        self.client.force_login(self.admin.user)
        hay = self.client.get(reverse("anuncios:lista"), {"q": "Aviso real"})
        self.assertContains(hay, "Aviso real")
        no_hay = self.client.get(reverse("anuncios:lista"), {"q": "zzz-no-existe-zzz"})
        self.assertNotContains(no_hay, "Aviso real")


class XSSAlmacenadoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Arica")
        cls.condo = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad, edificios=1)
        User = get_user_model()
        cls.admin = Usuario.objects.create(
            user=User.objects.create_user("admin", password="Clave-segura-123"),
            nombre="A", apellido="B", email="admin@x.cl",
            rol=Usuario.Rol.ADMINISTRADOR, condominio=cls.condo,
        )

    def test_anuncio_con_script_se_muestra_escapado(self):
        """Un anuncio cuyo título/descr. trae <script> no debe llegar crudo al HTML."""
        self.client.force_login(self.admin.user)
        for carga in PAYLOADS_XSS:
            AnuncioOficial.objects.create(condominio=self.condo, autor=self.admin, titulo=carga, descripcion=carga)
        respuesta = self.client.get(reverse("anuncios:lista"))
        self.assertEqual(respuesta.status_code, 200)
        cuerpo = respuesta.content.decode()
        # El navegador no debe recibir las etiquetas activas; Django las escapa a &lt;script&gt;
        self.assertNotIn("<script>alert('xss')</script>", cuerpo)
        self.assertNotIn("<img src=x onerror=alert(1)>", cuerpo)
        self.assertNotIn("<svg/onload=alert(1)>", cuerpo)
        self.assertIn("&lt;script&gt;", cuerpo)  # la versión escapada sí aparece
