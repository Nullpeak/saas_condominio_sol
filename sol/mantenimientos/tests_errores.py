"""Control de errores del módulo de mantenciones: nada debe terminar en un error 500."""
import io
import shutil
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from core.models import Ciudad, Condominio, Usuario
from .models import DocumentoMantenimiento, ElementoMantenimiento, RegistroMantenimiento

MEDIA = tempfile.mkdtemp()


def imagen_png():
    salida = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(salida, "PNG")
    return salida.getvalue()


@override_settings(MEDIA_ROOT=MEDIA)
class ControlErroresMantencionesTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condo = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad)
        auth = get_user_model().objects.create_user("gestor", password="clave-segura-123")
        cls.gestor = Usuario.objects.create(user=auth, condominio=cls.condo, nombre="G", apellido="T",
                                            email="g@x.cl", rol=Usuario.Rol.GESTOR)
        cls.bombas = ElementoMantenimiento.objects.create(condominio=cls.condo, categoria="Agua", nombre="Bombas")
        cls.porton = ElementoMantenimiento.objects.create(condominio=cls.condo, categoria="Accesos", nombre="Portón")

    def setUp(self):
        self.client.force_login(self.gestor.user)

    def registrar(self, **extra):
        datos = {"fecha": timezone.localdate().isoformat(), "tipo_mantenimiento": "preventivo",
                 "estado": "programado", "descripcion": "Revisión general", "tipo_documento": "otro"}
        datos.update(extra)
        return self.client.post(reverse("mantenimientos:detalle", args=[self.bombas.pk]), datos)

    # ------------------------------------------------------------ errores 500 que existían
    def test_filtro_de_condominio_invalido_no_cae(self):
        self.assertEqual(self.client.get(reverse("mantenimientos:lista") + "?condominio=abc").status_code, 200)

    def test_usuario_sin_perfil_es_redirigido(self):
        sin_perfil = get_user_model().objects.create_user("solo-django", password="x")
        self.client.force_login(sin_perfil)
        self.assertEqual(self.client.get(reverse("mantenimientos:lista")).status_code, 302)

    def test_documento_sin_archivo_en_disco_avisa(self):
        registro = RegistroMantenimiento.objects.create(elemento=self.bombas, fecha=timezone.localdate(), descripcion="x")
        documento = DocumentoMantenimiento(registro=registro, nombre="Factura")
        documento.archivo.save("f.pdf", ContentFile(b"%PDF-1.4"), save=True)
        documento.archivo.storage.delete(documento.archivo.name)
        r = self.client.get(reverse("mantenimientos:documento", args=[documento.pk]), follow=True)
        self.assertRedirects(r, reverse("mantenimientos:detalle", args=[self.bombas.pk]))
        self.assertContains(r, "No se encontró el archivo")

    # ------------------------------------------------------------ datos que antes se aceptaban
    def test_fechas_fuera_de_rango(self):
        self.assertContains(self.registrar(fecha="9999-12-31"), "debe estar entre")
        self.assertContains(self.registrar(fecha="0001-01-01"), "debe estar entre")
        lejana = (timezone.localdate() + timedelta(days=365 * 20)).isoformat()
        self.assertContains(self.registrar(proximo_mantenimiento=lejana), "debe estar entre")
        self.assertFalse(RegistroMantenimiento.objects.exists())

    def test_textos_demasiado_largos(self):
        self.assertContains(self.registrar(descripcion="x" * 6000), "admite hasta 5.000 caracteres")
        self.assertFalse(RegistroMantenimiento.objects.exists())

    def test_documentos_se_revisan_por_contenido(self):
        falso = SimpleUploadedFile("factura.pdf", b"no soy pdf", content_type="application/pdf")
        self.assertContains(self.registrar(documentos=falso), "no es un PDF válido")
        exe = SimpleUploadedFile("foto.jpg", b"MZ\x90\x00", content_type="image/jpeg")
        self.assertContains(self.registrar(documentos=exe), "no es una imagen válida")
        self.assertFalse(RegistroMantenimiento.objects.exists())
        real = SimpleUploadedFile("foto.jpg", imagen_png(), content_type="image/jpeg")  # PNG con extensión .jpg
        self.assertEqual(self.registrar(documentos=real).status_code, 302)
        self.assertEqual(DocumentoMantenimiento.objects.count(), 1)

    def test_nombre_repetido_sin_importar_mayusculas(self):
        r = self.client.post(reverse("mantenimientos:editar_elemento", args=[self.porton.pk]),
                             {"categoria": "Accesos", "nombre": "BOMBAS"})
        self.assertContains(r, "Ya existe otro equipo o servicio llamado")
        r = self.client.post(reverse("mantenimientos:crear_elemento"),
                             {"condominio": self.condo.pk, "categoria": "Agua", "nombre": "bombas"})
        self.assertContains(r, "Ya existe un equipo o servicio llamado")

    def test_muestra_todos_los_errores_juntos_y_con_el_campo(self):
        r = self.client.post(reverse("mantenimientos:crear_elemento"), {
            "condominio": self.condo.pk, "categoria": "c" * 100, "nombre": "Nuevo",
            "correo_actual": "no-es-correo", "notas": "z" * 6000,
        })
        self.assertContains(r, "Notas: admite hasta 5.000")
        self.assertContains(r, "Categoría: admite hasta 80 caracteres")
        self.assertContains(r, "Correo:")

    def test_si_falla_el_disco_no_queda_registro_a_medias(self):
        archivo = SimpleUploadedFile("factura.pdf", b"%PDF-1.4 ok", content_type="application/pdf")
        with mock.patch.object(DocumentoMantenimiento.archivo.field.storage, "save", side_effect=OSError("disco lleno")):
            r = self.registrar(documentos=archivo)
        self.assertContains(r, "No se pudieron guardar los documentos adjuntos")
        self.assertFalse(RegistroMantenimiento.objects.exists())
