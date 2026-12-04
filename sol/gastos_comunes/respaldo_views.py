from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_GET

from core.models import Unidad, Usuario
from .models import ItemGasto


ROLES_GESTION = {Usuario.Rol.SUPER, Usuario.Rol.ADMINISTRADOR, Usuario.Rol.GESTOR}


@login_required
@require_GET
def abrir_respaldo_gasto(request, gasto_id):
    """Entrega un comprobante solo a personas con acceso al condominio/unidad."""
    gasto = get_object_or_404(
        ItemGasto.objects.select_related("periodo__condominio", "edificio", "unidad__edificio"),
        pk=gasto_id,
    )
    if not gasto.respaldo:
        raise Http404("Este gasto no tiene un respaldo adjunto.")

    usuario = request.user.usuario
    if usuario.rol in ROLES_GESTION:
        if not usuario.puede_acceder_condominio(gasto.periodo.condominio_id):
            return HttpResponseForbidden("No tienes acceso a este respaldo.")
    elif usuario.rol == Usuario.Rol.RESIDENTE:
        unidades = Unidad.objects.filter(
            Q(dueno=usuario) | Q(arrendatario=usuario),
            edificio__condominio_id=gasto.periodo.condominio_id,
        )
        if gasto.alcance == ItemGasto.Alcance.EDIFICIO:
            unidades = unidades.filter(edificio_id=gasto.edificio_id)
        elif gasto.alcance == ItemGasto.Alcance.UNIDAD:
            unidades = unidades.filter(pk=gasto.unidad_id)
        if not unidades.exists():
            return HttpResponseForbidden("No tienes acceso a este respaldo.")
    else:
        return HttpResponseForbidden("No tienes acceso a este respaldo.")

    tipos_permitidos = {
        ".pdf": "application/pdf",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
    }
    content_type = tipos_permitidos.get(Path(gasto.respaldo.name).suffix.lower())
    if not content_type or not gasto.respaldo.storage.exists(gasto.respaldo.name):
        raise Http404("No se encontró el archivo de respaldo.")

    respuesta = FileResponse(
        gasto.respaldo.open("rb"),
        as_attachment=False,
        filename=Path(gasto.respaldo.name).name,
        content_type=content_type,
    )
    respuesta["X-Content-Type-Options"] = "nosniff"
    respuesta["Cache-Control"] = "private, no-store"
    return respuesta
