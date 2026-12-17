import os

from django.core.exceptions import ValidationError
from PIL import Image, UnidentifiedImageError


MAX_DOCUMENTO_BYTES = 25 * 1024 * 1024
EXTENSIONES_PERMITIDAS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
# Formatos de imagen reales que se aceptan (lo que reconoce Pillow al abrir el archivo)
FORMATOS_IMAGEN = {"JPEG", "PNG", "WEBP"}


def validar_documento(archivo):
    """
    Acepta PDF o imágenes revisando el contenido del archivo, no lo que declara el
    navegador: un ejecutable renombrado a .jpg o un texto renombrado a .pdf se rechaza.
    """
    extension = os.path.splitext(archivo.name)[1].lower()
    if extension not in EXTENSIONES_PERMITIDAS:
        raise ValidationError("Adjunta un PDF o una imagen (JPG, PNG o WEBP).")
    if archivo.size == 0:
        raise ValidationError(f"«{archivo.name}» está vacío.")
    if archivo.size > MAX_DOCUMENTO_BYTES:
        raise ValidationError(f"«{archivo.name}» pesa más de 25 MB.")
    try:
        archivo.seek(0)
        if extension == ".pdf":
            if not archivo.read(5).startswith(b"%PDF"):
                raise ValidationError(f"«{archivo.name}» no es un PDF válido.")
        else:
            try:
                with Image.open(archivo) as imagen:
                    formato = imagen.format
                    imagen.verify()
            except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
                raise ValidationError(f"«{archivo.name}» no es una imagen válida o está dañada.")
            if formato not in FORMATOS_IMAGEN:
                raise ValidationError(f"«{archivo.name}» no es una imagen JPG, PNG o WEBP.")
    finally:
        archivo.seek(0)
