"""
Lógica compartida que usan varias pantallas.

crear_condominio() es la única forma de crear un condominio: la usan el launch (primer
condominio) y la pantalla "Crear condominio". Así los dos crean exactamente lo mismo:
condominio, edificios y todas sus unidades.
"""
from django.db import transaction
from django.utils import timezone

from launch.ciudades import ciudades_chile

from . import numeracion
from .audit import agrupar_eventos_creacion_condominio
from .models import Ciudad, Condominio, EspacioEstacionamiento, Reservacion


MOTIVO_HORARIO_RESERVA = (
    "Horario no disponible: la disponibilidad del área común cambió y ya no cubre "
    "el horario reservado."
)


def cancelar_reservas_fuera_de_horario(area, actor=None):
    """Cancela y notifica reservas futuras que ya no caben en los horarios del área."""
    horarios = list(area.horarios.all())
    ahora = timezone.now()
    reservas = Reservacion.objects.filter(
        area_comun=area,
        tipo_reserva=Reservacion.Tipo.AREA_COMUN,
        estado__in=(Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO),
        fecha_reserva__gt=ahora,
    ).select_related("unidad", "usuario")

    canceladas = 0
    for reserva in reservas.iterator():
        if not _reserva_cubierta_por_horario(reserva, horarios):
            reserva.estado = Reservacion.Estado.CANCELADO
            reserva.motivo_cancelacion = MOTIVO_HORARIO_RESERVA
            reserva._actor = actor
            reserva.save(update_fields=["estado", "motivo_cancelacion"])
            canceladas += 1
    return canceladas


def _reserva_cubierta_por_horario(reserva, horarios):
    if not reserva.fin_reserva:
        return False
    inicio = timezone.localtime(reserva.fecha_reserva)
    fin = timezone.localtime(reserva.fin_reserva)
    if inicio.date() != fin.date():
        return False
    return any(
        horario.dia_semana == inicio.weekday()
        and horario.hora_inicio <= inicio.time() <= horario.hora_fin
        and horario.hora_inicio <= fin.time() <= horario.hora_fin
        for horario in horarios
    )


@transaction.atomic
def crear_condominio(datos):
    """
    `datos` es el cleaned_data de launch.forms.CondominioForm:
    nombre, direccion, ciudad, edificios, numero_pisos, viviendas_por_piso,
    formato_numeracion, plan_edificios, portada (opcional) y
    estimado_personas_departamento (opcional).

    `plan_edificios` trae la configuración de cada edificio (pisos, viviendas, posiciones
    que no existen, subterráneo y estacionamientos). Si no viene, todos quedan iguales.
    """
    # La tabla Ciudad se completa con las ciudades de Chile; si escribieron una que
    # no está en la lista (una comuna, por ejemplo), se crea.
    Ciudad.objects.bulk_create([Ciudad(nombre=n) for n in ciudades_chile()], ignore_conflicts=True)
    ciudad = Ciudad.objects.filter(nombre__iexact=datos["ciudad"]).first()
    if ciudad is None:
        ciudad = Ciudad.objects.create(nombre=datos["ciudad"])

    condominio = Condominio.objects.create(
        nombre=datos["nombre"],
        direccion=datos["direccion"],
        ciudad=ciudad,
        edificios=datos["edificios"],  # Condominio.save() crea los Edificio vacíos
        formato_numeracion=datos.get("formato_numeracion") or numeracion.COMPACTO,
        portada=datos.get("portada") or "",
        estimado_personas_departamento=datos.get("estimado_personas_departamento"),
    )
    plan = {p["numero"]: p for p in datos.get("plan_edificios") or []}
    # A cada edificio se le asigna su configuración; al guardarlo, Edificio.save()
    # genera solo las unidades que existen (sin las posiciones omitidas).
    for edificio in condominio.edificios_set.order_by("numero"):
        conf = plan.get(edificio.numero) or {
            "numero_pisos": datos["numero_pisos"], "viviendas_por_piso": datos["viviendas_por_piso"],
        }
        configurar_edificio(edificio, conf)
    agrupar_eventos_creacion_condominio(condominio)
    return condominio


def _siguiente_estacionamiento(condominio):
    """Próximo número E-### libre del condominio (los estacionamientos se numeran seguidos)."""
    usados = [
        int(numero[2:]) for numero in condominio.estacionamientos.values_list("numero", flat=True)
        if numero.startswith("E-") and numero[2:].isdigit()
    ]
    return max(usados, default=0) + 1


def configurar_edificio(edificio, conf):
    """
    Aplica a un edificio sin unidades su configuración (pisos, viviendas por piso, posiciones
    omitidas, subterráneo) y crea sus unidades y estacionamientos de subterráneo.
    `conf` es un elemento del plan de CondominioForm.planificar().
    """
    edificio.numero_pisos = conf["numero_pisos"]
    edificio.viviendas_por_piso = conf["viviendas_por_piso"]
    edificio.posiciones_omitidas = conf.get("posiciones_omitidas") or {}
    edificio.subterraneo = conf.get("subterraneo", False)
    edificio.save()  # Edificio.save() genera las unidades
    cantidad = conf.get("estacionamientos") or 0
    if cantidad:
        desde = _siguiente_estacionamiento(edificio.condominio)
        EspacioEstacionamiento.objects.bulk_create([
            EspacioEstacionamiento(
                condominio=edificio.condominio, edificio=edificio, subterraneo=True,
                tipo=EspacioEstacionamiento.Tipo.RESIDENTE,  # sin asignar: se asignan después
                numero=f"E-{n:03d}",
            )
            for n in range(desde, desde + cantidad)
        ])


@transaction.atomic
def agregar_edificios(condominio, plan):
    """Crea los edificios nuevos de `plan` (Editar condominio) con sus unidades y estacionamientos."""
    from .models import Edificio

    creados = []
    for conf in plan:
        edificio = Edificio.objects.create(
            condominio=condominio, numero=conf["numero"],
            nombre=numeracion.nombre_edificio(conf["numero"], condominio.formato_numeracion),
        )
        configurar_edificio(edificio, conf)
        creados.append(edificio)
    return creados

