"""
Texto del reglamento: sacarlo de un archivo (PDF, Word o .txt) y darle estructura
(títulos y artículos) para armar el índice y los enlaces a cada artículo.

Sin dependencias pesadas: Word se lee como zip + XML (igual que los Excel del proyecto)
y PDF con `pypdf`. Un PDF escaneado (fotos de páginas) no tiene texto: se avisa.
"""
import io
import os
import re
import unicodedata
import zipfile
import xml.etree.ElementTree as ET

EXTENSIONES = {".pdf", ".docx", ".txt"}
MAX_BYTES = 10 * 1024 * 1024
MAX_CARACTERES = 500_000


class ErrorArchivo(Exception):
    """Mensaje pensado para mostrarse tal cual a la persona."""


# ------------------------------------------------------------------ archivo
def validar_archivo(archivo):
    extension = os.path.splitext(archivo.name)[1].lower()
    if extension == ".doc":
        raise ErrorArchivo("Los archivos .doc antiguos no se pueden leer. Ábrelo en Word y guárdalo como .docx o PDF.")
    if extension not in EXTENSIONES:
        raise ErrorArchivo("Sube un archivo PDF, Word (.docx) o de texto (.txt).")
    if archivo.size > MAX_BYTES:
        raise ErrorArchivo("El archivo pesa más de 10 MB.")
    archivo.seek(0)
    inicio = archivo.read(5)
    archivo.seek(0)
    if extension == ".pdf" and not inicio.startswith(b"%PDF"):
        raise ErrorArchivo("El archivo no es un PDF válido.")
    if extension == ".docx" and not inicio.startswith(b"PK"):
        raise ErrorArchivo("El archivo no es un documento de Word (.docx) válido.")
    return extension


def extraer_texto(archivo):
    """Devuelve (texto, aviso). `aviso` es un texto para la persona o cadena vacía."""
    extension = validar_archivo(archivo)
    datos = archivo.read()
    archivo.seek(0)
    if extension == ".pdf":
        texto = _pdf(datos)
    elif extension == ".docx":
        texto = _docx(datos)
    else:
        texto = _txt(datos)
    texto = limpiar(texto)
    if len(texto) < 40:
        if extension == ".pdf":
            raise ErrorArchivo(
                "No se encontró texto en el PDF. Probablemente es un documento escaneado (fotos de páginas): "
                "escribe o pega el texto, y sube igual el PDF como respaldo."
            )
        raise ErrorArchivo("El archivo no tiene texto suficiente.")
    aviso = ""
    if len(texto) > MAX_CARACTERES:
        texto = texto[:MAX_CARACTERES]
        aviso = "El texto era muy largo y se cortó al final. Revísalo antes de publicar."
    elif extension == ".pdf":
        aviso = "Texto sacado del PDF: revisa los saltos de línea y los títulos antes de publicar."
    return texto, aviso


def _pdf(datos):
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        raise ErrorArchivo("Falta instalar la librería pypdf en el servidor (pipenv install pypdf).")
    try:
        lector = PdfReader(io.BytesIO(datos))
        if lector.is_encrypted:
            try:
                lector.decrypt("")
            except Exception:
                raise ErrorArchivo("El PDF está protegido con contraseña.")
        return "\n\n".join((pagina.extract_text() or "") for pagina in lector.pages)
    except ErrorArchivo:
        raise
    except (PdfReadError, ValueError, KeyError, OSError):
        raise ErrorArchivo("No se pudo leer el PDF. Puede estar dañado.")


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx(datos):
    try:
        with zipfile.ZipFile(io.BytesIO(datos)) as z:
            xml = z.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError):
        raise ErrorArchivo("No se pudo leer el documento de Word.")
    try:
        raiz = ET.fromstring(xml)
    except ET.ParseError:
        raise ErrorArchivo("No se pudo leer el documento de Word.")
    parrafos = []
    for p in raiz.iter(f"{W}p"):
        partes = []
        for nodo in p.iter():
            if nodo.tag == f"{W}t" and nodo.text:
                partes.append(nodo.text)
            elif nodo.tag == f"{W}tab":
                partes.append("\t")
            elif nodo.tag in (f"{W}br", f"{W}cr"):
                partes.append("\n")
        parrafos.append("".join(partes))
    # En Word cada párrafo es un bloque: se separan con línea en blanco.
    return "\n\n".join(parrafos)


def _txt(datos):
    for codificacion in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return datos.decode(codificacion)
        except UnicodeDecodeError:
            continue
    return datos.decode("utf-8", errors="replace")


def limpiar(texto):
    """Normaliza saltos de línea, une palabras cortadas con guion y líneas partidas a mitad de frase."""
    texto = texto.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ").replace("\x0c", "\n")
    lineas = [re.sub(r"[ \t]+", " ", l).strip() for l in texto.split("\n")]
    resultado = []
    for linea in lineas:
        if resultado and resultado[-1] and linea:
            anterior = resultado[-1]
            # "copro-\npiedad" -> "copropiedad"
            if anterior.endswith("-") and linea[:1].islower():
                resultado[-1] = anterior[:-1] + linea
                continue
            # Línea cortada a mitad de frase (típico de PDF): se une si la siguiente sigue en minúscula
            if not re.search(r"[.:;!?»)\]]$", anterior) and linea[:1].islower() and not es_encabezado(linea):
                resultado[-1] = anterior + " " + linea
                continue
        resultado.append(linea)
    texto = "\n".join(resultado)
    texto = re.sub(r"\n{3,}", "\n\n", texto)
    return texto.strip()


# ------------------------------------------------------------------ estructura
ORDINALES = r"PRIMERO|SEGUNDO|TERCERO|CUARTO|QUINTO|SEXTO|S[ÉE]PTIMO|OCTAVO|NOVENO|D[ÉE]CIMO|[ÚU]NICO|FINAL|TRANSITORIO"
# "TÍTULO I", "Capítulo 3: De las áreas comunes", "DISPOSICIONES TRANSITORIAS"...
# Se exige el número para no confundir una frase que empieza con "Capítulo".
RE_TITULO = re.compile(
    rf"^(?:(?:T[ÍI]TULO|CAP[ÍI]TULO|P[ÁA]RRAFO|SECCI[ÓO]N)\s+(?:[IVXLCDM]+|\d+|{ORDINALES})\b"
    rf"|DISPOSICI[ÓO]N(?:ES)?\s+(?:GENERALES|TRANSITORIAS?|FINALES?)\b).*$",
    re.IGNORECASE,
)
RE_ARTICULO = re.compile(
    rf"^(ART[ÍI]CULO|ART\.)\s*((?:\d+|{ORDINALES})(?:\s*(?:bis|ter))?)\s*[º°o]?\.?\s*(?:[.:\-–—]+\s*)?(.*)$",
    re.IGNORECASE,
)


def es_encabezado(linea):
    return bool(RE_ARTICULO.match(linea) or (RE_TITULO.match(linea) and len(linea) <= 120))


def _ancla(prefijo, texto):
    base = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return prefijo + "-" + (re.sub(r"[^a-z0-9]+", "-", base).strip("-") or "x")


def estructurar(texto):
    """
    Divide el texto en bloques para mostrarlo:
      {"tipo": "titulo", "texto", "id"}
      {"tipo": "articulo", "encabezado", "texto", "id"}   (texto = lo que sigue en la misma línea)
      {"tipo": "parrafo", "texto"}
    """
    bloques, usados = [], set()

    def id_unico(prefijo, texto):
        ancla = _ancla(prefijo, texto)
        candidato, n = ancla, 2
        while candidato in usados:
            candidato, n = f"{ancla}-{n}", n + 1
        usados.add(candidato)
        return candidato

    parrafo = []

    def cerrar_parrafo():
        if parrafo:
            bloques.append({"tipo": "parrafo", "texto": "\n".join(parrafo)})
            parrafo.clear()

    for linea in (texto or "").replace("\r\n", "\n").split("\n"):
        limpia = linea.strip()
        if not limpia:
            cerrar_parrafo()
            continue
        articulo = RE_ARTICULO.match(limpia)
        if articulo:
            cerrar_parrafo()
            numero = re.sub(r"\s+", " ", articulo.group(2)).strip()
            encabezado = f"Artículo {numero}"
            bloques.append({"tipo": "articulo", "encabezado": encabezado, "texto": articulo.group(3).strip(),
                            "id": id_unico("articulo", numero)})
            continue
        # "TÍTULO I" en una línea y su nombre en mayúsculas en la siguiente: un solo título
        if (not parrafo and bloques and bloques[-1]["tipo"] == "titulo" and bloques[-1].get("solo_numero")
                and limpia.isupper() and len(limpia) <= 100):
            bloques[-1]["texto"] += " · " + limpia
            bloques[-1]["solo_numero"] = False
            continue
        if RE_TITULO.match(limpia) and len(limpia) <= 120:
            cerrar_parrafo()
            solo_numero = bool(re.fullmatch(rf"\S+\s+(?:[IVXLCDM]+|\d+|{ORDINALES})\.?", limpia, re.IGNORECASE))
            bloques.append({"tipo": "titulo", "texto": limpia, "id": id_unico("titulo", limpia), "solo_numero": solo_numero})
            continue
        parrafo.append(limpia)
    cerrar_parrafo()
    return bloques


def indice(bloques):
    return [b for b in bloques if b["tipo"] in ("titulo", "articulo")]
