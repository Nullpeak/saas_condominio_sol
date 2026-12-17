from django.db import transaction
from django.utils import timezone

from core.models import AreaComun, Reservacion
from .models import CierreAreaComun, RegistroMantenimiento


def cancelar_reservas_del_dia(area, fecha, motivo, actor=None):
    """Cancela las reservas futuras activas del área en la fecha cerrada."""
    ahora = timezone.now()
    reservas = Reservacion.objects.filter(
        area_comun=area,
        tipo_reserva=Reservacion.Tipo.AREA_COMUN,
        fecha_reserva__date=fecha,
        fin_reserva__gt=ahora,
        estado__in=(Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO),
    ).select_related("unidad", "usuario")
    canceladas = 0
    for reserva in reservas.iterator():
        reserva.estado = Reservacion.Estado.CANCELADO
        reserva.motivo_cancelacion = motivo
        reserva._actor = actor
        reserva.save(update_fields=["estado", "motivo_cancelacion"])
        canceladas += 1
    return canceladas


@transaction.atomic
def crear_cierre_area(area, fecha, motivo, actor=None):
    cierre = CierreAreaComun.objects.create(
        area_comun=area, fecha=fecha, motivo=motivo, creado_por=actor, activo=True,
    )
    canceladas = cancelar_reservas_del_dia(area, fecha, motivo, actor)
    return cierre, canceladas


@transaction.atomic
def sincronizar_cierre_mantenimiento(registro, actor=None):
    """Mantiene el cierre generado por una mantención programada en su fecha real."""
    cierre = getattr(registro, "cierre_reserva_area", None)
    debe_cerrar = bool(
        registro.area_comun_id
        and registro.estado in (
            RegistroMantenimiento.Estado.PROGRAMADO,
            RegistroMantenimiento.Estado.EN_CURSO,
        )
    )
    if not debe_cerrar:
        if cierre and cierre.activo:
            cierre.activo = False
            cierre.save(update_fields=["activo", "actualizado"])
        return 0

    area = AreaComun.objects.select_for_update().get(pk=registro.area_comun_id)
    motivo = f"Área fuera de servicio por mantenimiento: {registro.descripcion[:190]}".strip()
    if cierre is None:
        cierre = CierreAreaComun.objects.create(
            area_comun=area,
            fecha=registro.fecha,
            motivo=motivo[:240],
            mantenimiento=registro,
            creado_por=actor or registro.creado_por,
            activo=True,
        )
    else:
        cierre.area_comun = area
        cierre.fecha = registro.fecha
        cierre.motivo = motivo[:240]
        cierre.activo = True
        cierre.save(update_fields=["area_comun", "fecha", "motivo", "activo", "actualizado"])
    return cancelar_reservas_del_dia(
        cierre.area_comun, cierre.fecha, cierre.motivo, actor or registro.creado_por,
    )


def area_cerrada(area, fecha):
    return CierreAreaComun.objects.filter(
        area_comun=area, fecha=fecha, activo=True,
    ).exists()
