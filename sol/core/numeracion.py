"""
Numeración de edificios y unidades. Cada condominio elige su formato al crearse
(Condominio.formato_numeracion) y todo el sistema numera con estas funciones.

Ejemplos para el edificio 1, piso 3, posición 2:
    compacto     -> 1-32    (piso + posición con el mínimo de dígitos; así funcionaba antes)
    dos_digitos  -> 1-302   (posición siempre con al menos dos dígitos: el clásico "depto 302")
    letra        -> A-302   (edificio con letra en vez de número)
    letra_corto  -> A-32    (edificio con letra y piso + posición compactos)
"""

COMPACTO = "compacto"
DOS_DIGITOS = "dos_digitos"
LETRA = "letra"
LETRA_COMPACTO = "letra_corto"
FORMATOS_CORTOS = (COMPACTO, LETRA_COMPACTO)

FORMATOS = (
    (DOS_DIGITOS, "1-302"),
    (COMPACTO, "1-32"),
    (LETRA, "A-302"),
    (LETRA_COMPACTO, "A-32"),
)


# Con más de 9 viviendas por piso, el formato compacto ya no puede usar un dígito para la
# vivienda: el piso 1 vivienda 11 y el piso 11 vivienda 1 serían ambos "1-111".
MAX_VIVIENDAS_COMPACTO = 9


def letra_edificio(numero):
    """1 -> A, 26 -> Z, 27 -> AA (como las columnas de una planilla)."""
    texto = ""
    while numero > 0:
        numero, resto = divmod(numero - 1, 26)
        texto = chr(65 + resto) + texto
    return texto


def etiqueta_edificio(numero, formato):
    return letra_edificio(numero) if formato in (LETRA, LETRA_COMPACTO) else str(numero)


def nombre_edificio(numero, formato):
    return f"Edificio {etiqueta_edificio(numero, formato)}"


def numero_unidad(formato, edificio_numero, piso, posicion, viviendas_por_piso):
    ancho = len(str(viviendas_por_piso or posicion))
    if formato not in FORMATOS_CORTOS:
        ancho = max(2, ancho)
    return f"{etiqueta_edificio(edificio_numero, formato)}-{piso}{posicion:0{ancho}d}"
