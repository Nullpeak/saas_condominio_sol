"""
Reglamento de copropiedad de cada condominio y, opcionalmente, reglas adicionales de un
edificio. Cada cambio publicado es una VersionReglamento nueva: así queda el historial
(quién, cuándo y por qué) y nunca se pisa una versión anterior.
"""
import os
import uuid

from django.db import models
from django.db.models import Q


def ruta_archivo(instance, filename):
    extension = os.path.splitext(filename)[1].lower()
    reglamento = instance.reglamento
    carpeta = reglamento.edificio_id or "general"
    return f"reglamentos/{reglamento.condominio_id}/{carpeta}/{uuid.uuid4().hex}{extension}"


class Reglamento(models.Model):
    condominio = models.ForeignKey("core.Condominio", on_delete=models.CASCADE, related_name="reglamentos")
    # Vacío = reglamento general del condominio. Con edificio = reglas adicionales de ese edificio.
    edificio = models.ForeignKey(
        "core.Edificio", on_delete=models.CASCADE, null=True, blank=True, related_name="reglamentos"
    )
    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["condominio", "edificio"], name="reglamento_unico_por_edificio"),
            # En SQL dos NULL no chocan entre sí, así que el general necesita su propia regla.
            models.UniqueConstraint(
                fields=["condominio"], condition=Q(edificio__isnull=True), name="reglamento_general_unico"
            ),
        ]

    def __str__(self):
        return f"{self.titulo} · {self.condominio}"

    @property
    def es_general(self):
        return self.edificio_id is None

    @property
    def titulo(self):
        return "Reglamento de copropiedad" if self.es_general else f"Reglas del {self.edificio.nombre}"

    def vigente(self):
        return self.versiones.order_by("-numero").first()


class VersionReglamento(models.Model):
    reglamento = models.ForeignKey(Reglamento, on_delete=models.CASCADE, related_name="versiones")
    numero = models.PositiveIntegerField()
    texto = models.TextField()
    # Documento original (PDF, Word o texto) como respaldo legal. Una versión puede
    # reutilizar el archivo de la anterior si solo se corrigió el texto.
    archivo = models.FileField(upload_to=ruta_archivo, blank=True)
    nombre_archivo = models.CharField(max_length=255, blank=True)
    nota = models.CharField(max_length=200, blank=True)
    autor = models.ForeignKey(
        "core.Usuario", on_delete=models.SET_NULL, null=True, blank=True, related_name="versiones_reglamento"
    )
    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-numero"]
        constraints = [
            models.UniqueConstraint(fields=["reglamento", "numero"], name="version_reglamento_unica"),
        ]

    def __str__(self):
        return f"{self.reglamento} · versión {self.numero}"
