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

# Títulos y subtítulos que vienen marcados como tales en Word se guardan con "# " y "## "
# al inicio de la línea; así el índice no depende de cómo se llamen ("TÍTULO I", "I. Objetivos"…).
MARCA_TITULO, MARCA_SUBTITULO = "# ", "## "


def _xml(z, nombre):
    try:
        return ET.fromstring(z.read(nombre))
    except (KeyError, ET.ParseError):
        return None


def _estilos(z):
    """Por estilo: nivel de esquema (0 = título), numeración y si es del índice automático de Word."""
    raiz = _xml(z, "word/styles.xml")
    estilos = {}
    if raiz is None:
        return estilos
    for estilo in raiz.iter(f"{W}style"):
        sid = estilo.get(f"{W}styleId")
        nombre_nodo = estilo.find(f"{W}name")
        nombre = (nombre_nodo.get(f"{W}val") if nombre_nodo is not None else "") or ""
        base = estilo.find(f"{W}basedOn")
        nivel = estilo.find(f"{W}pPr/{W}outlineLvl")
        num = estilo.find(f"{W}pPr/{W}numPr")
        estilos[sid] = {
            "nombre": nombre.lower(),
            "base": base.get(f"{W}val") if base is not None else None,
            "nivel": int(nivel.get(f"{W}val")) if nivel is not None else None,
            "num": _num_pr(num),
        }
    return estilos


def _num_pr(nodo):
    if nodo is None:
        return None
    num_id = nodo.find(f"{W}numId")
    ilvl = nodo.find(f"{W}ilvl")
    if num_id is None:
        return None
    return num_id.get(f"{W}val"), int(ilvl.get(f"{W}val")) if ilvl is not None else 0


def _dato_estilo(estilos, sid, clave):
    vistos = set()
    while sid and sid in estilos and sid not in vistos:
        vistos.add(sid)
        valor = estilos[sid][clave]
        if valor is not None:
            return valor
        sid = estilos[sid]["base"]
    return None


def _nivel_por_nombre(nombre):
    # "heading 1", "Título 2", "Titulo1"… (estilos integrados de Word)
    m = re.match(r"^(?:heading|t[íi]tulo)\s*(\d)$", nombre or "")
    return int(m.group(1)) - 1 if m else None


def _numeraciones(z):
    """numId -> {nivel: (formato, plantilla, inicio)} desde word/numbering.xml."""
    raiz = _xml(z, "word/numbering.xml")
    if raiz is None:
        return {}
    abstractos = {}
    for abstracto in raiz.iter(f"{W}abstractNum"):
        niveles = {}
        for lvl in abstracto.iter(f"{W}lvl"):
            fmt = lvl.find(f"{W}numFmt")
            txt = lvl.find(f"{W}lvlText")
            inicio = lvl.find(f"{W}start")
            niveles[int(lvl.get(f"{W}ilvl"))] = (
                fmt.get(f"{W}val") if fmt is not None else "decimal",
                txt.get(f"{W}val") if txt is not None else "",
                int(inicio.get(f"{W}val")) if inicio is not None else 1,
            )
        abstractos[abstracto.get(f"{W}abstractNumId")] = niveles
    numeros = {}
    for num in raiz.iter(f"{W}num"):
        abstracto = num.find(f"{W}abstractNumId")
        if abstracto is not None:
            numeros[num.get(f"{W}numId")] = abstractos.get(abstracto.get(f"{W}val"), {})
    return numeros


def _romano(n):
    valores = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
               (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
    resultado = ""
    for valor, letra in valores:
        while n >= valor:
            resultado += letra
            n -= valor
    return resultado


def _formatear_numero(n, formato):
    if formato == "upperRoman":
        return _romano(n)
    if formato == "lowerRoman":
        return _romano(n).lower()
    if formato in ("upperLetter", "lowerLetter"):
        letra = chr(ord("A") + (n - 1) % 26)
        return letra if formato == "upperLetter" else letra.lower()
    if formato == "decimalZero":
        return f"{n:02d}"
    return str(n)


class _Contador:
    """Reproduce la numeración automática de Word ("I.", "1.2", "a)") que no viene en el texto."""

    def __init__(self, numeraciones):
        self.numeraciones = numeraciones
        self.cuentas = {}

    def etiqueta(self, num_id, ilvl):
        niveles = self.numeraciones.get(num_id)
        if not niveles or num_id == "0" or ilvl not in niveles:
            return ""
        formato, plantilla, inicio = niveles[ilvl]
        if formato in ("bullet", "none"):
            return "• " if formato == "bullet" else ""
        cuentas = self.cuentas.setdefault(num_id, {})
        cuentas[ilvl] = cuentas.get(ilvl, inicio - 1) + 1
        for mas_profundo in [n for n in cuentas if n > ilvl]:
            del cuentas[mas_profundo]

        def reemplazo(m):
            nivel = int(m.group(1)) - 1
            fmt, _, ini = niveles.get(nivel, ("decimal", "", 1))
            return _formatear_numero(cuentas.get(nivel, ini), fmt)

        texto = re.sub(r"%(\d)", reemplazo, plantilla).strip()
        return (texto + " ") if texto else ""


def _parrafos_de_indice(raiz):
    """Párrafos del índice automático de Word (tabla de contenido): se omiten, la app arma el suyo."""
    omitir = set()
    for sdt in raiz.iter(f"{W}sdt"):
        galeria = sdt.find(f"{W}sdtPr/{W}docPartObj/{W}docPartGallery")
        if galeria is not None and "contents" in (galeria.get(f"{W}val") or "").lower():
            omitir.update(id(p) for p in sdt.iter(f"{W}p"))
    return omitir


def _docx(datos):
    try:
        z = zipfile.ZipFile(io.BytesIO(datos))
        xml = z.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError):
        raise ErrorArchivo("No se pudo leer el documento de Word.")
    try:
        raiz = ET.fromstring(xml)
    except ET.ParseError:
        raise ErrorArchivo("No se pudo leer el documento de Word.")
    with z:
        estilos = _estilos(z)
        contador = _Contador(_numeraciones(z))
    omitir = _parrafos_de_indice(raiz)

    parrafos = []
    for p in raiz.iter(f"{W}p"):
        if id(p) in omitir:
            continue
        partes = []
        for nodo in p.iter():
            if nodo.tag == f"{W}t" and nodo.text:
                partes.append(nodo.text)
            elif nodo.tag == f"{W}tab":
                partes.append("\t")
            elif nodo.tag in (f"{W}br", f"{W}cr"):
                partes.append("\n")
        texto = "".join(partes).strip()
        ppr = p.find(f"{W}pPr")
        estilo_nodo = ppr.find(f"{W}pStyle") if ppr is not None else None
        sid = estilo_nodo.get(f"{W}val") if estilo_nodo is not None else None
        nombre_estilo = estilos.get(sid, {}).get("nombre", "")
        if nombre_estilo.startswith("toc"):
            continue  # líneas del índice de Word ("toc 1", "TOC Heading")
        num = _num_pr(ppr.find(f"{W}numPr")) if ppr is not None else None
        num = num or _dato_estilo(estilos, sid, "num")
        etiqueta = contador.etiqueta(*num) if num and texto else ""
        if not texto:
            parrafos.append("")
            continue
        nivel_nodo = ppr.find(f"{W}outlineLvl") if ppr is not None else None
        nivel = int(nivel_nodo.get(f"{W}val")) if nivel_nodo is not None else _dato_estilo(estilos, sid, "nivel")
        if nivel is None:
            nivel = _nivel_por_nombre(nombre_estilo)
        texto = etiqueta + texto
        if nivel is not None and nivel < 9 and len(texto) <= 200 and "\n" not in texto:
            texto = (MARCA_TITULO if nivel == 0 else MARCA_SUBTITULO) + texto
        parrafos.append(texto)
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


# "I. Identificación del problema", "IV) Disposiciones finales": título con número romano,
# en una línea corta. No termina en punto seguido de texto ni en número de página.
RE_ROMANO = re.compile(r"^([IVXLC]{1,6})[.)]\s+([A-ZÁÉÍÓÚÑ¿¡\"«].{1,100})$")
# Línea de un índice copiado: "IV. Objetivos del Proyecto. 7" o "Objetivos ........ 7"
RE_LINEA_INDICE = re.compile(r"(?:\.{3,}|…+|\s|\.|\t)\s*\d{1,4}$")
RE_MARCA = re.compile(r"^(#{1,3})\s+(\S.*)$")


def _parece_linea_indice(linea):
    """'IV. Objetivos 7' es una línea de índice; 'CAPÍTULO 3' no (es el número del capítulo)."""
    if re.fullmatch(rf"\S+\s+(?:[IVXLCDM]+|\d+|{ORDINALES})\.?", linea, re.IGNORECASE):
        return False
    return bool(RE_LINEA_INDICE.search(linea))


def _es_titulo_romano(linea):
    m = RE_ROMANO.match(linea)
    return bool(m) and not _parece_linea_indice(linea) and linea.count(". ") <= 1


def es_encabezado(linea):
    return bool(
        RE_MARCA.match(linea) or RE_ARTICULO.match(linea) or _es_titulo_romano(linea)
        or (RE_TITULO.match(linea) and len(linea) <= 120 and not _parece_linea_indice(linea))
    )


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
        marca = RE_MARCA.match(limpia)
        if marca:
            cerrar_parrafo()
            contenido = marca.group(2).strip()
            articulo = RE_ARTICULO.match(contenido)
            if articulo:
                numero = re.sub(r"\s+", " ", articulo.group(2)).strip()
                bloques.append({"tipo": "articulo", "encabezado": f"Artículo {numero}",
                                "texto": articulo.group(3).strip(), "id": id_unico("articulo", numero)})
            elif len(marca.group(1)) == 1:
                bloques.append({"tipo": "titulo", "texto": contenido, "id": id_unico("titulo", contenido)})
            else:
                bloques.append({"tipo": "subtitulo", "texto": contenido, "id": id_unico("subtitulo", contenido)})
            continue
        if _es_titulo_romano(limpia):
            cerrar_parrafo()
            bloques.append({"tipo": "titulo", "texto": limpia, "id": id_unico("titulo", limpia)})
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
        if RE_TITULO.match(limpia) and len(limpia) <= 120 and not _parece_linea_indice(limpia):
            cerrar_parrafo()
            solo_numero = bool(re.fullmatch(rf"\S+\s+(?:[IVXLCDM]+|\d+|{ORDINALES})\.?", limpia, re.IGNORECASE))
            bloques.append({"tipo": "titulo", "texto": limpia, "id": id_unico("titulo", limpia), "solo_numero": solo_numero})
            continue
        parrafo.append(limpia)
    cerrar_parrafo()
    return bloques


def _nombre_articulo(texto):
    """'Mascotas. Se permiten…' -> 'Mascotas' (nombre corto al inicio del artículo, si lo tiene)."""
    m = re.match(r"^([A-ZÁÉÍÓÚÑ][^.:;]{1,60})[.:]\s", texto or "")
    if m and len(m.group(1).split()) <= 7:
        return m.group(1).strip()
    return ""


def indice(bloques):
    entradas = [b for b in bloques if b["tipo"] in ("titulo", "subtitulo", "articulo")]
    for b in entradas:
        if b["tipo"] == "articulo":
            b["nombre"] = _nombre_articulo(b["texto"])
    return entradas
