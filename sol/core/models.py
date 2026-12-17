import os
from io import BytesIO
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import logging
from django.conf import settings
from django.utils.text import slugify
from PIL import Image, ImageOps
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db.models import F, Q
from django.core.files.base import ContentFile
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from . import numeracion
from .validators import (
    formatear_rut, normalizar_email, normalizar_espacios, normalizar_nombre_propio, normalizar_patente, validar_imagen,
    validar_rut,
)

# Create your models here.
logger = logging.getLogger(__name__)


def proponer_alicuotas_iguales(unidades):
    """Devuelve alícuotas iguales que suman exactamente 100, con seis decimales."""
    unidades = list(unidades)
    if not unidades:
        return []
    precision = Decimal("0.000001")
    base = (Decimal("100") / len(unidades)).quantize(
        precision, rounding=ROUND_HALF_UP
    )
    diferencia = int(((Decimal("100") - base * len(unidades)) / precision).to_integral_value())
    ajuste = precision if diferencia > 0 else -precision
    return [
        (unidad, base + (ajuste if indice < abs(diferencia) else Decimal("0")))
        for indice, unidad in enumerate(unidades)
    ]


def actualizar_alicuotas_iguales(condominio):
    """Reparte el 100% entre las unidades activas cuando el condominio usa partes iguales."""
    if not condominio or not condominio.alicuotas_iguales_automaticas:
        return 0
    unidades = list(Unidad.objects.filter(
        edificio__condominio=condominio,
        edificio__activo=True,
        activo=True,
    ).order_by("pk"))
    propuestas = proponer_alicuotas_iguales(unidades)
    for unidad, alicuota in propuestas:
        unidad.alicuota = alicuota
    if propuestas:
        Unidad.objects.bulk_update(unidades, ["alicuota"])
    return len(propuestas)


def programar_recalculo_borradores(condominio_id):
    """Actualiza los borradores ya calculados al cambiar el conjunto de unidades."""
    if not condominio_id:
        return

    def recalcular():
        from gastos_comunes.models import Periodo
        from gastos_comunes.services import calcular_periodo

        borradores = Periodo.objects.filter(
            condominio_id=condominio_id,
            estado=Periodo.Estado.BORRADOR,
            liquidaciones__isnull=False,
        ).distinct()
        for periodo in borradores.iterator():
            try:
                calcular_periodo(periodo)
            except ValidationError:
                # Un borrador con alícuotas oficiales incompletas queda pendiente de revisión.
                continue
            except Exception:
                logger.exception(
                    "No se pudo actualizar automáticamente el borrador de gastos comunes %s",
                    periodo.pk,
                )

    transaction.on_commit(recalcular)


def imagen_a_jpg(archivo, max_lado, calidad):
    """
    Convierte cualquier imagen subida a JPG comprimido: corrige la rotación de las fotos
    del celular, aplana la transparencia sobre blanco y la achica a `max_lado` px como máximo.
    Devuelve un ContentFile listo para FieldFile.save().
    """
    img = ImageOps.exif_transpose(Image.open(archivo))
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        fondo = Image.new("RGB", img.size, "white")
        fondo.paste(img.convert("RGBA"), mask=img.convert("RGBA").split()[-1])
        img = fondo
    else:
        img = img.convert("RGB")
    img.thumbnail((max_lado, max_lado))
    salida = BytesIO()
    img.save(salida, format="JPEG", quality=calidad, optimize=True)
    return ContentFile(salida.getvalue())


def reemplazar_imagen(instancia, campo, nombre, contenido):
    """
    Guarda `contenido` en el campo con un nombre fijo (avatar.jpg, portada_sol.jpg...).
    Antes borra el archivo anterior: si no, el storage no pisa el existente y le agrega
    letras al azar (avatar_x7Gh2.jpg).
    """
    archivo = getattr(instancia, campo)
    if instancia.pk:
        anterior = type(instancia).objects.filter(pk=instancia.pk).values_list(campo, flat=True).first()
        if anterior:
            archivo.storage.delete(anterior)
    # Si otro registro ya usa ese nombre (dos condominios llamados igual), el storage le agrega un sufijo
    archivo.save(nombre, contenido, save=False)
class Condominio(models.Model):
    class ModalidadMora(models.TextChoices):
        REGLAMENTO_TIPO = "reglamento_tipo", "Reglamento tipo (50% del interés corriente)"
        REGLAMENTO_PROPIO = "reglamento_propio", "Tasa definida en el reglamento del condominio"

    nombre = models.CharField(max_length=150)
    direccion = models.CharField(max_length=255)
    ciudad = models.ForeignKey("Ciudad",on_delete=models.PROTECT,related_name="condominios",)
    portada = models.ImageField(upload_to="condominios/portadas/", blank=True, validators=[validar_imagen])
    edificios = models.PositiveSmallIntegerField(default=1,validators=[MinValueValidator(1)],)
    creado = models.DateTimeField(auto_now_add=True)
    activo = models.BooleanField(default=True)
    modalidad_mora = models.CharField(
        max_length=20,
        choices=ModalidadMora.choices,
        default=ModalidadMora.REGLAMENTO_TIPO,
    )
    tasa_mora_anual = models.DecimalField(
        max_digits=7, decimal_places=4, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Porcentaje anual indicado en el reglamento propio del condominio.",
    )
    fundamento_tasa_mora = models.CharField(max_length=180, blank=True)
    # Referencia, no un límite: sirve para avisar cuando una unidad informa muchas más personas.
    # Cómo se numeran edificios y unidades (ver core/numeracion.py). Se elige al crear el condominio.
    formato_numeracion = models.CharField(
        max_length=14, choices=numeracion.FORMATOS, default=numeracion.COMPACTO,
    )
    estimado_personas_departamento = models.PositiveSmallIntegerField(
        "Estimado de personas por departamento",
        null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(20)],
    )
    alicuotas_iguales_automaticas = models.BooleanField(
        default=False,
        help_text="Recalcula las alícuotas entre unidades activas cuando cambia su cantidad.",
    )

    class Meta:
        db_table = "condominio"

    def __str__(self):
        return self.nombre

    def save(self, *args, **kwargs):
        self.nombre = normalizar_espacios(self.nombre)
        self.direccion = normalizar_espacios(self.direccion)
        if self.portada and not self.portada._committed:
            # Toda portada nueva queda como JPG: condominios/portadas/portada_<nombre>.jpg
            nombre = f"portada_{slugify(self.nombre).replace('-', '_') or 'condominio'}.jpg"
            reemplazar_imagen(self, "portada", nombre, imagen_a_jpg(self.portada, 1920, 82))
        es_nuevo = self._state.adding
        with transaction.atomic():
            super().save(*args, **kwargs)
            if es_nuevo:
                Edificio.objects.bulk_create(
                    [
                        Edificio(condominio=self, numero=i, nombre=numeracion.nombre_edificio(i, self.formato_numeracion))
                        for i in range(1, self.edificios + 1)
                    ]
                )
#
class Edificio(models.Model):
    condominio = models.ForeignKey(Condominio,on_delete=models.CASCADE,related_name="edificios_set",)
    numero = models.PositiveSmallIntegerField()  # la "X" del numero de unidad
    nombre = models.CharField(max_length=50)
    activo = models.BooleanField(default=True)
    numero_pisos = models.PositiveSmallIntegerField(null=True,blank=True,validators=[MinValueValidator(2), MaxValueValidator(20)],)
    viviendas_por_piso = models.PositiveSmallIntegerField(null=True,blank=True,validators=[MinValueValidator(1)],)
    subterraneo = models.BooleanField(default=False)
    # Posiciones que no existen en cada piso, ej. {"1": [2, 3]}: el piso 1 no tiene las
    # posiciones 2 y 3 (aseo, escalera, la parte de arriba de un dúplex...). Así esas
    # unidades nunca se crean, ni al generar ni al cambiar pisos/viviendas después.
    posiciones_omitidas = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "edificio"
        constraints = [
            models.UniqueConstraint(fields=["condominio", "numero"],name="edificio_numero_unico_por_condominio",),
            models.UniqueConstraint(fields=["condominio", "nombre"],name="edificio_nombre_unico_por_condominio",),
        ]

    def __str__(self):
        return f"{self.nombre} - {self.condominio}"

    def posiciones_validas(self):
        """(piso, posición) de todas las unidades que deben existir según la configuración."""
        if not self.numero_pisos or not self.viviendas_por_piso:
            return set()
        omitidas = self.posiciones_omitidas or {}
        return {
            (piso, posicion)
            for piso in range(1, self.numero_pisos + 1)
            for posicion in range(1, self.viviendas_por_piso + 1)
            if posicion not in set(omitidas.get(str(piso), ()))
        }

    def numero_para(self, piso, posicion):
        formato = self.condominio.formato_numeracion if self.condominio_id else numeracion.COMPACTO
        return numeracion.numero_unidad(formato, self.numero, piso, posicion, self.viviendas_por_piso)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            super().save(*args, **kwargs)
            if (
                self.numero_pisos
                and self.viviendas_por_piso
                and not self.unidades.exists()
            ):
                self.generar_unidades()

    @transaction.atomic
    def desactivar(self):
        """Desactiva el edificio y todas sus unidades activas. Devuelve cuántas unidades se desactivaron."""
        self.activo = False
        self.save(update_fields=["activo"])
        desactivadas = self.unidades.filter(activo=True).update(activo=False, desactivada_por_edificio=True)
        actualizar_alicuotas_iguales(self.condominio)
        if desactivadas:
            programar_recalculo_borradores(self.condominio_id)
        return desactivadas

    @transaction.atomic
    def reactivar(self):
        """
        Reactiva el edificio y solo las unidades que se apagaron junto con él (y que siguen
        dentro de la configuración de pisos y viviendas). Devuelve cuántas se reactivaron.
        """
        self.activo = True
        self.save(update_fields=["activo"])
        apagadas = self.unidades.filter(desactivada_por_edificio=True)
        dentro = apagadas
        if self.numero_pisos and self.viviendas_por_piso:
            validas = self.posiciones_validas()
            dentro = apagadas.filter(pk__in=[u.pk for u in apagadas if (u.piso, u.posicion) in validas])
        reactivadas = dentro.update(activo=True, desactivada_por_edificio=False)
        apagadas.update(desactivada_por_edificio=False)  # las que quedaron fuera de la configuración siguen inactivas
        actualizar_alicuotas_iguales(self.condominio)
        if reactivadas:
            programar_recalculo_borradores(self.condominio_id)
        return reactivadas

    @transaction.atomic
    def sincronizar_unidades(self, configuracion_anterior=None, posiciones_anteriores=None):
        """Alinea el estado de las unidades con la distribución del edificio."""
        if not self.numero_pisos or not self.viviendas_por_piso:
            return 0, 0, 0

        existentes = list(self.unidades.all())
        posiciones_existentes = {(unidad.piso, unidad.posicion) for unidad in existentes}
        validas = self.posiciones_validas()
        desactivar = [
            unidad.pk
            for unidad in existentes
            if unidad.activo and (unidad.piso, unidad.posicion) not in validas
        ]
        if desactivar:
            self.unidades.filter(pk__in=desactivar).update(activo=False)

        reactivar = []
        if posiciones_anteriores is not None:
            if self.activo:
                reactivar = [
                    unidad.pk for unidad in existentes
                    if not unidad.activo
                    and (unidad.piso, unidad.posicion) in validas
                ]
        elif configuracion_anterior and all(
            valor is not None for valor in configuracion_anterior
        ):
            pisos_anteriores, viviendas_anteriores = configuracion_anterior
            reactivar = [
                unidad.pk
                for unidad in existentes
                if not unidad.activo
                and (unidad.piso, unidad.posicion) in validas
                and (
                    unidad.piso > pisos_anteriores
                    or unidad.posicion > viviendas_anteriores
                )
            ]
        if reactivar:
            self.unidades.filter(pk__in=reactivar).update(
                activo=True,
                desactivada_por_edificio=False,
            )

        nuevas = [
            Unidad(
                edificio=self,
                piso=piso,
                posicion=posicion,
                numero_unidad=self.numero_para(piso, posicion),
            )
            for piso, posicion in sorted(validas)
            if (piso, posicion) not in posiciones_existentes
        ]
        if nuevas:
            Unidad.objects.bulk_create(nuevas)
        if nuevas or desactivar or reactivar:
            actualizar_alicuotas_iguales(self.condominio)
            programar_recalculo_borradores(self.condominio_id)
        return len(nuevas), len(desactivar), len(reactivar)

    def generar_unidades(self):
        nuevas = [
                Unidad(
                    edificio=self,
                    piso=piso,
                    posicion=pos,
                    numero_unidad=self.numero_para(piso, pos),
                )
                for piso, pos in sorted(self.posiciones_validas())
            ]
        if nuevas:
            Unidad.objects.bulk_create(nuevas)
        actualizar_alicuotas_iguales(self.condominio)
        if nuevas:
            programar_recalculo_borradores(self.condominio_id)
#
class Unidad(models.Model):
    edificio = models.ForeignKey(Edificio,on_delete=models.CASCADE,related_name="unidades",)
    piso = models.PositiveSmallIntegerField()
    posicion = models.PositiveSmallIntegerField()
    numero_unidad = models.CharField(max_length=10)
    activo = models.BooleanField(default=True)
    cantidad_residentes = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(20)],)
    # True si la unidad quedó inactiva porque se desactivó su edificio (no a mano).
    # Al reactivar el edificio se reactivan solo estas; las desactivadas a mano siguen inactivas.
    desactivada_por_edificio = models.BooleanField(default=False)
    propietario_vive = models.BooleanField(default=True)
    dueno = models.ForeignKey("Usuario",on_delete=models.PROTECT,null=True,blank=True,related_name="unidades_propias",)
    arrendatario = models.ForeignKey("Usuario",on_delete=models.SET_NULL,null=True,blank=True,related_name="unidades_arrendadas",)
    # Porcentaje de participación oficial (ej. 0.580000 representa 0,58 %).
    alicuota = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)])

    def __str__(self):
        return f"Unidad {self.numero_unidad} - {self.edificio}"

    @property
    def estacionamientos_extra(self):
        # El primer estacionamiento va incluido, desde el segundo se cobra
        return max(self.estacionamientos.count() - 1, 0)

    @property
    def estimado_personas(self):
        return self.edificio.condominio.estimado_personas_departamento

    @property
    def excede_estimado(self):
        """True si informa más personas que el estimado del condominio (solo es un aviso)."""
        estimado = self.estimado_personas
        return bool(estimado and self.cantidad_residentes and self.cantidad_residentes > estimado)

    class Meta:
        db_table = "unidad"
        constraints = [
            models.UniqueConstraint(
                fields=["edificio", "numero_unidad"],
                name="unidad_numero_unico_por_edificio",
            ),
            models.UniqueConstraint(
                fields=["edificio", "piso", "posicion"],
                name="unidad_posicion_unica_por_edificio",
            ),
        ]

    def __str__(self):
        return f"Unidad {self.numero_unidad} - {self.edificio}"

def user_directory_path(instance, filename):
    # user es opcional, así que hay que tener un respaldo si no existe
    carpeta = instance.user.username if instance.user_id else (instance.slug or "sin_usuario")
    return f"user_images/{carpeta}/{filename}"

class Ciudad(models.Model):
    nombre = models.CharField(max_length=50, unique=True)

    class Meta:
        db_table = "ciudad"
        verbose_name_plural = "ciudades"

    def __str__(self):
        return self.nombre
#
class Usuario(models.Model):
    class Rol(models.TextChoices):
        SUPER = "Super Administrador", "super administrador"
        ADMINISTRADOR = "Administrador", "administrador"
        GESTOR = "Gestor", "gestor"
        RESIDENTE = "Residente", "residente"
    user = models.OneToOneField(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,null=True,blank=True,)
    condominio = models.ForeignKey("Condominio",on_delete=models.SET_NULL,null=True,blank=True,related_name="staff",)
    condominios_administrados = models.ManyToManyField(
        "Condominio",
        blank=True,
        related_name="administradores_asignados",
    )
    nombre = models.CharField(max_length=30)
    nombre2 = models.CharField(max_length=30, blank=True)
    apellido = models.CharField(max_length=30)
    apellido2 = models.CharField(max_length=30, blank=True)
    avatar = models.ImageField(upload_to=user_directory_path, null=True, blank=True)
    rut = models.CharField(max_length=12,blank=True,null=True,unique=True,validators=[validar_rut],)
    rol = models.CharField(verbose_name="Rol",choices=Rol.choices,default=Rol.RESIDENTE)
    slug = models.SlugField(unique=True, blank=True, null=True)
    email = models.EmailField(max_length=50, unique=True)
    telefono = models.CharField(max_length=15, blank=True)
    activo = models.BooleanField(default=True)

    class Meta:
        db_table = "usuario"

    def condominios_asignados(self):
        if self.rol == self.Rol.SUPER:
            return Condominio.objects.all()
        if self.rol == self.Rol.ADMINISTRADOR:
            return Condominio.objects.filter(
                Q(pk=self.condominio_id) | Q(administradores_asignados=self)
            ).distinct()
        if self.condominio_id:
            return Condominio.objects.filter(pk=self.condominio_id)
        return Condominio.objects.none()

    def puede_acceder_condominio(self, condominio_id):
        if self.rol == self.Rol.SUPER:
            return True
        return self.condominios_asignados().filter(pk=condominio_id).exists()

    def __str__(self):
        return f"{self.nombre} {self.apellido}"

    def _generar_slug(self):
        base_slug = slugify(f"{self.nombre} {self.apellido}")
        slug = base_slug
        num = 1
        while Usuario.objects.filter(slug=slug).exclude(pk=self.pk).exists():
            slug = f"{base_slug}-{num}"
            num += 1
        return slug

    def _comprimir_avatar(self):
        # Toda foto de perfil queda como user_images/<usuario>/avatar.jpg
        reemplazar_imagen(self, "avatar", "avatar.jpg", imagen_a_jpg(self.avatar, 512, 70))
        # El nombre ya no cambia entre una foto y otra; la señal de notificaciones usa esta marca
        self._avatar_cambiado = True

    def _normalizar_rut(self):
        # Un RUT vacío se guarda como None: si fuera "", el unique fallaría con el segundo usuario sin RUT
        self.rut = formatear_rut(self.rut) if self.rut else None

    def clean(self):
        super().clean()
        self._normalizar_rut()

    def save(self, *args, **kwargs):
        for campo in ("nombre", "nombre2", "apellido", "apellido2"):
            setattr(self, campo, normalizar_nombre_propio(getattr(self, campo)))
        self.email = normalizar_email(self.email)
        self._normalizar_rut()
        if not self.slug:
            self.slug = self._generar_slug()
        if self.avatar and not self.avatar._committed:
            self._comprimir_avatar()
        super().save(*args, **kwargs)
#
class Costo(models.Model):
    condominio = models.ForeignKey(Condominio,on_delete=models.CASCADE,related_name="costos",)
    nombre = models.CharField(max_length=100)
    monto = models.PositiveIntegerField()
    frecuente = models.BooleanField(default=False)

    class Meta:
        db_table = "costo"

    def __str__(self):
        return f"{self.nombre} - ${self.monto}"
#
class AreaComun(models.Model):
    condominio = models.ForeignKey(Condominio,on_delete=models.CASCADE,related_name="areas_comunes",)
    nombre = models.CharField(max_length=100)
    descripcion = models.TextField(blank=True)
    reglas = models.TextField("Reglas de uso", blank=True, max_length=5000)
    activo = models.BooleanField(default=True)
    capacidad = models.PositiveSmallIntegerField(null=True, blank=True)
    reservable = models.BooleanField(default=False)
    requiere_gastos_al_dia = models.BooleanField(default=False)
    duracion_maxima = models.PositiveSmallIntegerField(null=True,blank=True,validators=[MinValueValidator(1)],)
    permite_multiples_reservas_por_unidad_dia = models.BooleanField(default=True)
    requiere_reserva = models.BooleanField(default=True,)
    permite_reservas_consecutivas = models.BooleanField(default=False,)
    dias_anticipacion_maxima = models.PositiveSmallIntegerField(null=True,blank=True,validators=[MinValueValidator(1)],)
    costo = models.ForeignKey(Costo,on_delete=models.SET_NULL,null=True,blank=True,related_name="areas_comunes",)

    @property
    def lista_reglas(self):
        """Las reglas como lista: una por línea, sin viñetas ni líneas vacías."""
        lineas = (linea.strip().lstrip("-•*·").strip() for linea in (self.reglas or "").splitlines())
        return [linea for linea in lineas if linea]

    class Meta:
        db_table = "area_comun"
        verbose_name_plural = "areas comunes"

    def __str__(self):
        return f"{self.nombre} - {self.condominio}"
#
class HorarioAreaComun(models.Model):
    area_comun = models.ForeignKey(
        AreaComun,
        on_delete=models.CASCADE,
        related_name="horarios",
    )

    # 0 = lunes
    # 1 = martes
    # 2 = miércoles
    # 3 = jueves
    # 4 = viernes
    # 5 = sábado
    # 6 = domingo
    dia_semana = models.PositiveSmallIntegerField()

    hora_inicio = models.TimeField()
    hora_fin = models.TimeField()

    class Meta:
        db_table = "horario_area_comun"
        ordering = [
            "dia_semana",
            "hora_inicio",
        ]

    def __str__(self):
        return (
            f"{self.area_comun.nombre} - "
            f"{self.hora_inicio.strftime('%H:%M')} a "
            f"{self.hora_fin.strftime('%H:%M')}"
        )

    def clean(self):
        super().clean()

        if self.dia_semana < 0 or self.dia_semana > 6:
            raise ValidationError(
                "El día de la semana debe estar entre 0 y 6."
            )

        if self.hora_inicio >= self.hora_fin:
            raise ValidationError(
                "La hora de inicio debe ser anterior "
                "a la hora de término."
            )

#
class Pago(models.Model):
    class Estado(models.TextChoices):
        PENDIENTE = "pendiente", "Pendiente"
        PAGADO = "pagado", "Pagado"
        ATRASADO = "atrasado", "Atrasado"

    class MetodoPago(models.TextChoices):
        EFECTIVO = "efectivo", "Efectivo"
        DEBITO = "debito", "Tarjeta de débito"
        CREDITO = "credito", "Tarjeta de crédito"
        TRANSFERENCIA = "transferencia", "Transferencia"

    unidad = models.ForeignKey(
        Unidad,
        on_delete=models.CASCADE,
        related_name="pagos",
    )
    costo = models.ForeignKey(
        Costo,
        on_delete=models.PROTECT,
        related_name="pagos",
    )
    cantidad = models.PositiveSmallIntegerField(default=1)
    monto = models.PositiveIntegerField()
    detalles = models.CharField(max_length=255, blank=True)
    fecha_pago = models.DateField()
    fecha_pagado = models.DateField(null=True, blank=True)
    estado = models.CharField(
        max_length=10,
        choices=Estado.choices,
        default=Estado.PENDIENTE,
    )
    metodo_pago = models.CharField(
        max_length=15,
        choices=MetodoPago.choices,
        blank=True,
    )

    class Meta:
        db_table = "pago"
        indexes = [
            models.Index(fields=["estado"]),
            models.Index(fields=["fecha_pago"]),
        ]
    @property
    def esta_atrasado(self):
        return self.estado == self.Estado.PENDIENTE and self.fecha_pago < timezone.localdate()
    
    def __str__(self):
        return f"{self.costo.nombre} - {self.unidad} ({self.estado})"
#
class Reservacion(models.Model):
    class Tipo(models.TextChoices):
        INVITADO = "invitado", "Invitado"
        AREA_COMUN = "area_comun", "Área común"

    class Estado(models.TextChoices):
        PENDIENTE = "pendiente", "Pendiente"
        APROBADO = "aprobado", "Reservada"
        COMPLETADO = "completada", "Completada"
        RECHAZADO = "rechazado", "Rechazado"
        CANCELADO = "cancelado", "Cancelado"

    tipo_reserva = models.CharField(max_length=10, choices=Tipo.choices)
    usuario = models.ForeignKey(Usuario,on_delete=models.PROTECT,related_name="reservaciones",)
    unidad = models.ForeignKey(Unidad,on_delete=models.PROTECT,related_name="reservaciones",)
    fecha = models.DateTimeField(auto_now_add=True)
    fecha_reserva = models.DateTimeField()
    fin_reserva = models.DateTimeField(null=True, blank=True)
    estado = models.CharField(max_length=10, choices=Estado.choices, default=Estado.APROBADO)
    cantidad_personas = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(1000)])
    notas = models.TextField(blank=True)
    motivo_cancelacion = models.TextField(blank=True)
    area_comun = models.ForeignKey(AreaComun,on_delete=models.PROTECT,null=True,blank=True,related_name="reservaciones",)
    nombre_invitado = models.CharField(max_length=100, blank=True)
    invitado = models.ForeignKey("Invitado",on_delete=models.SET_NULL,null=True,blank=True,related_name="reservaciones",)

    class Meta:
        db_table = "reservacion"
        indexes = [
            models.Index(fields=["estado"]),
            models.Index(fields=["fecha_reserva"]),
        ]

    def __str__(self):
        return f"Reserva #{self.pk} - {self.get_tipo_reserva_display()}"

    def clean(self):
        super().clean()
        if not self.fin_reserva:
            raise ValidationError("Debes indicar cuándo termina la reserva.")
        if self.tipo_reserva == self.Tipo.AREA_COMUN:
            if not self.area_comun_id:
                raise ValidationError("Debes seleccionar un área común.")
            if self.area_comun_id and not self.area_comun.activo:
                raise ValidationError("El área común está desactivada y no admite nuevas reservas.")
            if self.nombre_invitado:
                raise ValidationError("Una reserva de área común no lleva invitado.")
            if self.area_comun_id and self.area_comun.capacidad and self.cantidad_personas > self.area_comun.capacidad:
                raise ValidationError({"cantidad_personas": f"La capacidad máxima del área es de {self.area_comun.capacidad} personas."})
            if self.area_comun_id and self.fecha_reserva:
                from mantenimientos.servicios import area_cerrada

                fecha_local = timezone.localtime(self.fecha_reserva).date()
                if area_cerrada(self.area_comun, fecha_local):
                    raise ValidationError({
                        "fecha_reserva": "El área común está cerrada para reservas en la fecha seleccionada."
                    })
        elif self.tipo_reserva == self.Tipo.INVITADO:
            if not self.nombre_invitado:
                raise ValidationError("Debes indicar el nombre del invitado.")
            if self.area_comun_id:
                raise ValidationError("Una reserva de invitado no lleva área común.")

    def save(self, *args, **kwargs):
        self.nombre_invitado = normalizar_nombre_propio(self.nombre_invitado)
        crear_invitado = (
            self.tipo_reserva == self.Tipo.INVITADO
            and self.nombre_invitado
            and not self.invitado_id
        )
        with transaction.atomic():
            super().save(*args, **kwargs)
            if crear_invitado:
                self.invitado = Invitado.objects.create(
                    condominio=self.unidad.edificio.condominio,
                    edificio=self.unidad.edificio,
                    unidad=self.unidad,
                    nombre=self.nombre_invitado,
                )
                super().save(update_fields=["invitado"])
#
class Invitado(models.Model):
    class Estado(models.TextChoices):
        PENDIENTE = "pendiente", "Pendiente"
        CHECK_IN = "check_in", "Check-in"
        CHECK_OUT = "check_out", "Check-out"

    condominio = models.ForeignKey(Condominio,on_delete=models.SET_NULL,null=True,blank=True,related_name="invitados",)
    edificio = models.ForeignKey(Edificio,on_delete=models.SET_NULL,null=True,blank=True,related_name="invitados",)
    unidad = models.ForeignKey(Unidad,on_delete=models.SET_NULL,null=True,blank=True,related_name="invitados",)
    nombre = models.CharField(max_length=100)
    patente_vehiculo = models.CharField(max_length=10, blank=True)
    tiempo_llegada = models.DateTimeField(null=True, blank=True)
    tiempo_salida = models.DateTimeField(null=True, blank=True)
    estado = models.CharField(max_length=10, choices=Estado.choices, default=Estado.PENDIENTE)

    class Meta:
        db_table = "invitado"

    def __str__(self):
        return f"{self.nombre} - {self.unidad}"

    def save(self, *args, **kwargs):
        self.nombre = normalizar_nombre_propio(self.nombre)
        self.patente_vehiculo = normalizar_patente(self.patente_vehiculo)
        super().save(*args, **kwargs)
#
# Ticket y TicketArchivo se movieron a la app "tickets" (tickets/models.py).
# Esta función se queda aquí solo porque la referencia core/migrations/0001_initial.py.
def ticket_archivo_path(instance, filename):
    return f"tickets/{instance.ticket_id}/{filename}"
#
class Anuncio(models.Model):
    condominio = models.ForeignKey(Condominio,on_delete=models.CASCADE,related_name="anuncios",)
    usuario = models.ForeignKey(Usuario,on_delete=models.PROTECT,related_name="anuncios",)
    titulo = models.CharField(max_length=150)
    contenido = models.TextField()
    creado = models.DateTimeField(auto_now_add=True)
    pin = models.BooleanField(default=False)

    class Meta:
        db_table = "anuncio"
        ordering = ["-pin", "-creado"]

    def __str__(self):
        return self.titulo

    def clean(self):
        super().clean()
        if self.usuario.rol.nombre not in ("Gestor", "Administrador"):
            raise ValidationError(
                "Solo un gestor o administrador puede crear anuncios."
            )
        if self.usuario.condominio_id != self.condominio_id:
            raise ValidationError(
                "El usuario no pertenece a este condominio."
            )
#
class EspacioEstacionamiento(models.Model):
    class Tipo(models.TextChoices):
        RESIDENTE = "residente", "Residente"
        VISITA = "visita", "Visita"

    condominio = models.ForeignKey(Condominio,on_delete=models.CASCADE,related_name="estacionamientos",)
    edificio = models.ForeignKey(Edificio,on_delete=models.SET_NULL,null=True,blank=True,related_name="estacionamientos",)
    numero = models.CharField(max_length=10)
    tipo = models.CharField(max_length=10, choices=Tipo.choices)
    subterraneo = models.BooleanField(default=False)
    unidad = models.ForeignKey(Unidad,on_delete=models.SET_NULL, null=True,blank=True,related_name="estacionamientos",)
    ocupado = models.BooleanField(default=False)

    class Meta:
        db_table = "espacio_estacionamiento"
        constraints = [
            models.UniqueConstraint(
                fields=["condominio", "numero"],
                name="estacionamiento_numero_unico_por_condominio",
            )
        ]

    def __str__(self):
        return f"{self.numero} ({self.get_tipo_display()})"

    def clean(self):
        super().clean()
        if self.tipo == self.Tipo.VISITA and self.unidad_id:
            raise ValidationError(
                "Un estacionamiento de visita no puede tener unidad asignada."
            )


class HistorialAdministrativo(models.Model):
    class Accion(models.TextChoices):
        CREAR = "crear", "Creación"
        ACTUALIZAR = "actualizar", "Actualización"
        ELIMINAR = "eliminar", "Eliminación"
        INICIO_SESION = "inicio_sesion", "Inicio de sesión"
        CALCULO = "calculo", "Cálculo de liquidación"

    creado = models.DateTimeField(auto_now_add=True, db_index=True)
    actor = models.ForeignKey(
        "Usuario", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="acciones_administrativas",
    )
    condominio = models.ForeignKey(
        "Condominio", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="historial_administrativo",
    )
    accion = models.CharField(max_length=20, choices=Accion.choices)
    modelo = models.CharField(max_length=80)
    objeto_id = models.CharField(max_length=80)
    objeto = models.CharField(max_length=180)
    campos = models.JSONField(default=list, blank=True)
    agrupado_en = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="eventos_agrupados",
    )

    class Meta:
        ordering = ["-creado", "-id"]
        indexes = [
            models.Index(fields=["condominio", "-creado"], name="core_hist_cond_fecha_idx"),
            models.Index(fields=["accion", "-creado"], name="core_hist_acc_fecha_idx"),
        ]

    def __str__(self):
        return f"{self.get_accion_display()} · {self.modelo} #{self.objeto_id}"


class DetalleCambioAlicuota(models.Model):
    """Snapshot de una alícuota dentro de una operación masiva auditada."""
    historial = models.ForeignKey(
        HistorialAdministrativo,
        on_delete=models.CASCADE,
        related_name="detalle_alicuotas",
    )
    edificio = models.CharField(max_length=120)
    unidad = models.CharField(max_length=30)
    alicuota_anterior = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    alicuota_nueva = models.DecimalField(max_digits=9, decimal_places=6)

    class Meta:
        ordering = ["edificio", "unidad", "pk"]
        indexes = [models.Index(fields=["historial", "edificio"], name="core_det_alic_hist_edif_idx")]


class SolicitudBajaArrendatario(models.Model):
    """
    El dueño de una unidad pide dar de baja a su arrendatario.
    La baja solo se aplica cuando un Administrador la aprueba, después de conversar con ambas partes.
    """
    class Estado(models.TextChoices):
        PENDIENTE = "pendiente", "Pendiente"
        APROBADA = "aprobada", "Aprobada"
        RECHAZADA = "rechazada", "Rechazada"
        CANCELADA = "cancelada", "Cancelada por el dueño"

    unidad = models.ForeignKey(Unidad, on_delete=models.CASCADE, related_name="solicitudes_baja")
    arrendatario = models.ForeignKey(Usuario, on_delete=models.PROTECT, related_name="bajas_recibidas")
    solicitante = models.ForeignKey(Usuario, on_delete=models.PROTECT, related_name="bajas_solicitadas")
    motivo = models.TextField(max_length=1000)
    estado = models.CharField(max_length=10, choices=Estado.choices, default=Estado.PENDIENTE)
    creado = models.DateTimeField(auto_now_add=True)
    resuelto_por = models.ForeignKey(
        Usuario, on_delete=models.SET_NULL, null=True, blank=True, related_name="bajas_resueltas",
    )
    resuelto_en = models.DateTimeField(null=True, blank=True)
    comentario_admin = models.TextField(max_length=1000, blank=True)

    class Meta:
        db_table = "solicitud_baja_arrendatario"
        ordering = ["-creado", "-id"]
        verbose_name = "solicitud de baja de arrendatario"
        verbose_name_plural = "solicitudes de baja de arrendatario"
        constraints = [
            models.UniqueConstraint(
                fields=["unidad"],
                condition=Q(estado="pendiente"),
                name="baja_pendiente_unica_por_unidad",
            ),
        ]

    def __str__(self):
        return f"Baja de {self.arrendatario} en {self.unidad}"
