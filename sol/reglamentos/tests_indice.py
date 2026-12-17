"""Índice del reglamento a partir de documentos reales (Word con estilos, índices copiados) y reglamento base."""
import io
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from core.models import Ciudad, Condominio, Usuario
from .texto import estructurar, extraer_texto, indice
from .views import plantilla_base

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx_con_estilos():
    """Word como los de una tesis o un reglamento con formato: títulos con estilo y numeración
    automática (I., II.), subtítulos y una tabla de contenidos al inicio."""
    def p(texto, estilo=None, num=None):
        ppr = ""
        if estilo or num:
            ppr = "<w:pPr>" + (f'<w:pStyle w:val="{estilo}"/>' if estilo else "")
            ppr += (f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{num}"/></w:numPr>' if num else "") + "</w:pPr>"
        return f"<w:p>{ppr}<w:r><w:t>{texto}</w:t></w:r></w:p>"

    indice_word = (
        '<w:sdt><w:sdtPr><w:docPartObj><w:docPartGallery w:val="Table of Contents"/></w:docPartObj></w:sdtPr><w:sdtContent>'
        + p("Contenido", "TtuloTDC") + p("I.Disposiciones generales3", "TDC1") + p("II.De la convivencia5", "TDC1")
        + "</w:sdtContent></w:sdt>"
    )
    cuerpo = (
        p("REGLAMENTO INTERNO") + indice_word
        + p("Disposiciones generales", "Titulo1", num="1")
        + p("Objeto", "Titulo2")
        + p("Este reglamento regula la convivencia del condominio.")
        + p("De la convivencia", "Titulo1", num="1")
        + p("Artículo 1. Se prohíben los ruidos molestos.", "Titulo2")
    )
    documento = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W}"><w:body>{cuerpo}</w:body></w:document>'
    estilos = (
        f'<?xml version="1.0" encoding="UTF-8"?><w:styles xmlns:w="{W}">'
        '<w:style w:styleId="Titulo1"><w:name w:val="heading 1"/></w:style>'
        '<w:style w:styleId="Titulo2"><w:name w:val="Mi subtítulo"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>'
        '<w:style w:styleId="TDC1"><w:name w:val="toc 1"/></w:style>'
        '<w:style w:styleId="TtuloTDC"><w:name w:val="TOC Heading"/></w:style>'
        "</w:styles>"
    )
    numeracion = (
        f'<?xml version="1.0" encoding="UTF-8"?><w:numbering xmlns:w="{W}">'
        '<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="upperRoman"/>'
        '<w:lvlText w:val="%1."/></w:lvl></w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        "</w:numbering>"
    )
    salida = io.BytesIO()
    with zipfile.ZipFile(salida, "w") as z:
        z.writestr("word/document.xml", documento)
        z.writestr("word/styles.xml", estilos)
        z.writestr("word/numbering.xml", numeracion)
    return salida.getvalue()


class IndiceTests(SimpleTestCase):
    def test_word_con_titulos_numeracion_y_tabla_de_contenidos(self):
        texto, _ = extraer_texto(SimpleUploadedFile("tesis.docx", docx_con_estilos()))
        self.assertNotIn("Disposiciones generales3", texto)     # la tabla de contenidos de Word se omite
        self.assertNotIn("Contenido", texto)
        entradas = [(b["tipo"], b.get("encabezado") or b.get("texto")) for b in indice(estructurar(texto))]
        self.assertEqual(entradas, [
            ("titulo", "I. Disposiciones generales"),              # la numeración automática se reconstruye
            ("subtitulo", "Objeto"),
            ("titulo", "II. De la convivencia"),
            ("articulo", "Artículo 1"),                           # un artículo con estilo de título sigue siendo artículo
        ])

    def test_titulos_con_numero_romano_y_lineas_de_indice_copiado(self):
        texto = (
            "Contenido\nI. Identificación del Problema 3\nII. Marco Teórico. 5\nCapítulo 2 ........ 14\n\n"
            "I. DISPOSICIONES GENERALES\nTexto.\n\nI. Las mascotas usan correa. Sus dueños limpian.\n\nCAPÍTULO 3\nTexto."
        )
        titulos = [b["texto"] for b in estructurar(texto) if b["tipo"] == "titulo"]
        self.assertEqual(titulos, ["I. DISPOSICIONES GENERALES", "CAPÍTULO 3"])

    def test_marcas_de_titulo_y_subtitulo(self):
        bloques = estructurar("# Normas generales\n## Horarios\nTexto.\n## Artículo 4. Uso del quincho")
        self.assertEqual([(b["tipo"], b.get("texto")) for b in bloques][:3],
                         [("titulo", "Normas generales"), ("subtitulo", "Horarios"), ("parrafo", "Texto.")])
        self.assertEqual(bloques[3]["encabezado"], "Artículo 4")

    def test_nombre_del_articulo_en_el_indice(self):
        entradas = indice(estructurar("Artículo 1. Mascotas. Se permiten con correa.\nArtículo 2. Se prohíbe fumar en los pasillos comunes del edificio."))
        self.assertEqual([b["nombre"] for b in entradas], ["Mascotas", ""])


class ReglamentoBaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ciudad = Ciudad.objects.create(nombre="Arica")
        cls.condo = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad, edificios=1)
        u = get_user_model().objects.create_user("admin", "a@x.cl", "clave-segura-123")
        cls.admin = Usuario.objects.create(user=u, nombre="A", apellido="B", email="a@x.cl",
                                           rol=Usuario.Rol.ADMINISTRADOR, condominio=cls.condo)

    def test_plantilla_completa_y_con_indice(self):
        texto = plantilla_base(self.condo)
        self.assertIn("Sol", texto)
        self.assertNotIn("{condominio}", texto)
        entradas = indice(estructurar(texto))
        self.assertEqual(sum(b["tipo"] == "titulo" for b in entradas), 8)
        self.assertEqual(sum(b["tipo"] == "articulo" for b in entradas), 27)

    def test_editor_ofrece_base_solo_en_reglamento_general(self):
        self.client.force_login(self.admin.user)
        url = reverse("reglamentos:editar", args=[self.condo.pk])
        self.assertContains(self.client.get(url), 'id="edPlantilla"')
        edificio = self.condo.edificios_set.first()
        self.assertNotContains(self.client.get(url, {"edificio": edificio.pk}), 'id="edPlantilla"')
