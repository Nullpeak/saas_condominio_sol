import io
import shutil
import tempfile
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import Ciudad, Condominio, Usuario
from notis.models import Notification
from .models import Reglamento, VersionReglamento
from .texto import ErrorArchivo, estructurar, extraer_texto, limpiar

MEDIA = tempfile.mkdtemp()

TEXTO = """TÍTULO I
DISPOSICIONES GENERALES

Artículo 1°.- El presente reglamento regula la convivencia.
Artículo 2. Las mascotas deben circular con correa.

TÍTULO II
DE LOS RUIDOS
Artículo 3. Se prohíben los ruidos molestos después de las 22:00."""


def pdf_con_texto(texto):
    """Arma un PDF mínimo con una línea de texto (sin librerías)."""
    contenido = f"BT /F1 12 Tf 72 720 Td ({texto}) Tj ET".encode("latin-1")
    objetos = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(contenido)).encode() + b" >>\nstream\n" + contenido + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    salida = io.BytesIO(); salida.write(b"%PDF-1.4\n"); offsets = []
    for i, obj in enumerate(objetos, start=1):
        offsets.append(salida.tell()); salida.write(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = salida.tell()
    salida.write(f"xref\n0 {len(objetos) + 1}\n0000000000 65535 f \n".encode())
    for o in offsets:
        salida.write(f"{o:010d} 00000 n \n".encode())
    salida.write(f"trailer\n<< /Size {len(objetos) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return salida.getvalue()


def docx_con_parrafos(*parrafos):
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    cuerpo = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in parrafos)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{w}"><w:body>{cuerpo}</w:body></w:document>'
    salida = io.BytesIO()
    with zipfile.ZipFile(salida, "w") as z:
        z.writestr("word/document.xml", xml)
    return salida.getvalue()


class TextoTests(TestCase):
    def test_estructura_titulos_y_articulos(self):
        bloques = estructurar(TEXTO)
        titulos = [b["texto"] for b in bloques if b["tipo"] == "titulo"]
        articulos = [b["encabezado"] for b in bloques if b["tipo"] == "articulo"]
        self.assertEqual(titulos, ["TÍTULO I · DISPOSICIONES GENERALES", "TÍTULO II · DE LOS RUIDOS"])
        self.assertEqual(articulos, ["Artículo 1", "Artículo 2", "Artículo 3"])
        self.assertEqual(bloques[1]["texto"], "El presente reglamento regula la convivencia.")
        self.assertEqual(len({b["id"] for b in bloques if "id" in b}), 5)   # anclas únicas

    def test_no_confunde_frases_con_titulos(self):
        bloques = estructurar("Capítulo aparte merece este tema.\nArtículos 5 y 6 se derogan.")
        self.assertTrue(all(b["tipo"] == "parrafo" for b in bloques))

    def test_limpiar_une_lineas_cortadas_del_pdf(self):
        self.assertEqual(limpiar("Los copro-\npietarios deben\npagar a tiempo."), "Los copropietarios deben pagar a tiempo.")
        self.assertEqual(limpiar("Son obligaciones:\na) pagar;"), "Son obligaciones:\na) pagar;")

    def test_extrae_docx_txt_y_pdf(self):
        texto, _ = extraer_texto(SimpleUploadedFile("r.docx", docx_con_parrafos("TÍTULO I", "Artículo 1. Las mascotas usan correa siempre.")))
        self.assertIn("Artículo 1. Las mascotas", texto)
        texto, _ = extraer_texto(SimpleUploadedFile("r.txt", "Artículo 1. Prohibido fumar en los pasillos comunes.".encode("cp1252")))
        self.assertIn("Prohibido fumar", texto)
        texto, aviso = extraer_texto(SimpleUploadedFile("r.pdf", pdf_con_texto("Articulo 1. Las visitas se anuncian en conserjeria.")))
        self.assertIn("Las visitas se anuncian", texto)
        self.assertIn("revisa", aviso.lower())

    def test_rechaza_doc_antiguo_falso_y_escaneado(self):
        with self.assertRaisesMessage(ErrorArchivo, ".docx"):
            extraer_texto(SimpleUploadedFile("viejo.doc", b"\xd0\xcf\x11\xe0 cualquier cosa"))
        with self.assertRaisesMessage(ErrorArchivo, "no es un PDF"):
            extraer_texto(SimpleUploadedFile("falso.pdf", b"hola"))
        with self.assertRaisesMessage(ErrorArchivo, "escaneado"):
            extraer_texto(SimpleUploadedFile("scan.pdf", pdf_con_texto("")))


@override_settings(MEDIA_ROOT=MEDIA)
class ReglamentoFlujoTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Santiago")
        cls.condo = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad, edificios=2)
        cls.otro = Condominio.objects.create(nombre="Luna", direccion="y", ciudad=ciudad, edificios=1)
        cls.e1, cls.e2 = cls.condo.edificios_set.order_by("numero")
        for ed in (cls.e1, cls.e2):
            ed.numero_pisos, ed.viviendas_por_piso = 2, 1
            ed.save()

        def perfil(nombre, rol, condominio):
            u = get_user_model().objects.create_user(nombre, f"{nombre}@x.cl", "clave-segura-123")
            return Usuario.objects.create(user=u, nombre=nombre, apellido="T", email=f"{nombre}@x.cl", rol=rol, condominio=condominio)

        cls.admin = perfil("admin", Usuario.Rol.ADMINISTRADOR, cls.condo)
        cls.gestor = perfil("gestor", Usuario.Rol.GESTOR, cls.condo)
        cls.res1 = perfil("res1", Usuario.Rol.RESIDENTE, cls.condo)
        cls.res2 = perfil("res2", Usuario.Rol.RESIDENTE, cls.condo)
        cls.ajeno = perfil("ajeno", Usuario.Rol.RESIDENTE, cls.otro)
        u1 = cls.e1.unidades.first(); u1.dueno = cls.res1; u1.save()
        u2 = cls.e2.unidades.first(); u2.dueno = cls.res2; u2.save()

    def publicar(self, perfil, texto=TEXTO, edificio=None, **extra):
        self.client.force_login(perfil.user)
        datos = {"texto": texto, "nota": extra.pop("nota", "")}
        if edificio:
            datos["edificio"] = edificio.pk
        datos.update(extra)
        with self.captureOnCommitCallbacks(execute=True):   # los avisos se crean al confirmar la transacción
            return self.client.post(reverse("reglamentos:editar", args=[self.condo.pk]), datos)

    def test_admin_publica_versiones_y_reutiliza_original(self):
        archivo = SimpleUploadedFile("reglamento.pdf", pdf_con_texto("Articulo 1. Texto"), content_type="application/pdf")
        self.publicar(self.admin, archivo=archivo, nota="Reglamento vigente")
        reg = Reglamento.objects.get(condominio=self.condo, edificio=None)
        v1 = reg.vigente()
        self.assertEqual((v1.numero, v1.nombre_archivo, v1.autor), (1, "reglamento.pdf", self.admin))
        self.publicar(self.admin, texto=TEXTO + "\nArtículo 4. Nuevo.", nota="Asamblea 13/12")
        v2 = reg.vigente()
        self.assertEqual(v2.numero, 2)
        self.assertEqual(v2.archivo.name, v1.archivo.name)              # mismo original
        self.publicar(self.admin, texto=TEXTO + "\nArtículo 4. Nuevo.")   # sin cambios
        self.assertEqual(reg.versiones.count(), 2)
        self.publicar(self.admin, texto=TEXTO + "\nArtículo 4. Nuevo.", quitar_archivo="on")
        self.assertFalse(reg.vigente().archivo)

    def test_gestor_y_residente_no_pueden_editar(self):
        for perfil in (self.gestor, self.res1):
            r = self.publicar(perfil)
            self.assertEqual(r.status_code, 302)
        self.assertFalse(VersionReglamento.objects.exists())

    def test_residentes_reciben_aviso_y_el_autor_no(self):
        Notification.objects.all().delete()
        self.publicar(self.admin, nota="Asamblea 13/12")
        avisados = set(Notification.objects.values_list("recipient__username", flat=True))
        self.assertEqual(avisados, {"res1", "res2"})
        self.assertIn("Asamblea 13/12", Notification.objects.first().message)

    def test_reglas_de_edificio_solo_para_sus_residentes(self):
        self.publicar(self.admin)
        Notification.objects.all().delete()
        self.publicar(self.admin, texto="Artículo 1. La azotea cierra a las 22:00.", edificio=self.e2)
        self.assertEqual(set(Notification.objects.values_list("recipient__username", flat=True)), {"res2"})
        reg_e2 = Reglamento.objects.get(edificio=self.e2)
        self.client.force_login(self.res1.user)
        r = self.client.get(reverse("reglamentos:lector") + f"?condominio={self.condo.pk}")
        self.assertNotContains(r, self.e2.nombre + "</a>")
        self.assertEqual(self.client.get(reverse("reglamentos:historial", args=[reg_e2.pk])).status_code, 404)
        self.client.force_login(self.res2.user)
        r = self.client.get(reverse("reglamentos:lector") + f"?condominio={self.condo.pk}&edificio={self.e2.pk}")
        self.assertContains(r, "La azotea cierra")
        self.assertContains(r, "además del reglamento general")

    def test_lector_muestra_indice_y_otro_condominio_no_lo_ve(self):
        archivo = SimpleUploadedFile("r.txt", b"Articulo 1. Texto de respaldo suficiente para guardar.", content_type="text/plain")
        self.publicar(self.admin, archivo=archivo)
        version = VersionReglamento.objects.get()
        self.client.force_login(self.res1.user)
        r = self.client.get(reverse("reglamentos:lector"))
        self.assertContains(r, 'href="#articulo-3"')
        self.assertContains(r, 'id="articulo-3"')
        self.assertNotContains(r, ">Editar<")
        self.assertEqual(self.client.get(reverse("reglamentos:archivo", args=[version.pk])).status_code, 200)
        self.client.force_login(self.ajeno.user)
        r = self.client.get(reverse("reglamentos:lector") + f"?condominio={self.condo.pk}")
        self.assertNotContains(r, "Las mascotas deben circular")     # cae a su propio condominio
        self.assertEqual(self.client.get(reverse("reglamentos:archivo", args=[version.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("reglamentos:version", args=[version.pk])).status_code, 404)

    def test_extraer_solo_admins(self):
        self.client.force_login(self.gestor.user)
        r = self.client.post(reverse("reglamentos:extraer"), {"archivo": SimpleUploadedFile("r.txt", b"Articulo 1. Algo")})
        self.assertEqual(r.status_code, 403)
        self.client.force_login(self.admin.user)
        r = self.client.post(reverse("reglamentos:extraer"), {"archivo": SimpleUploadedFile("r.docx", docx_con_parrafos("Artículo 1. Prohibido fumar en el ascensor."))})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Prohibido fumar", r.json()["texto"])
        r = self.client.post(reverse("reglamentos:extraer"), {"archivo": SimpleUploadedFile("r.doc", b"x")})
        self.assertEqual(r.status_code, 400)
