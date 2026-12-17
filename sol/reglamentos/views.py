import os
import mimetypes

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import FileResponse, Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.models import Condominio, Edificio, HistorialAdministrativo
from .models import Reglamento, VersionReglamento
from .permisos import condominios_visibles, edificios_visibles, puede_editar, puede_ver
from .texto import MAX_CARACTERES, ErrorArchivo, estructurar, extraer_texto, indice, validar_archivo


def _perfil(request):
    return getattr(request.user, "usuario", None)


def _url_lector(condominio_id, edificio_id=None):
    url = f"{reverse('reglamentos:lector')}?condominio={condominio_id}"
    return url + (f"&edificio={edificio_id}" if edificio_id else "")


def _entero(valor):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ lector
@login_required
def lector(request):
    perfil = _perfil(request)
    condominios = list(condominios_visibles(perfil).order_by("nombre"))
    if not condominios:
        return render(request, "reglamentos/lector.html", {"sin_condominio": True})

    elegido = _entero(request.GET.get("condominio"))
    condominio = next((c for c in condominios if c.pk == elegido), condominios[0])
    edificios = list(edificios_visibles(perfil, condominio).order_by("numero"))
    reglamentos = {
        r.edificio_id: r
        for r in Reglamento.objects.filter(condominio=condominio).select_related("edificio")
        if r.vigente() is not None
    }
    # Pestañas: el general siempre, y los edificios que tienen reglas propias y que la persona puede ver.
    pestanas = [{"edificio": None, "titulo": "Reglamento general", "reglamento": reglamentos.get(None)}]
    for edificio in edificios:
        if edificio.pk in reglamentos:
            pestanas.append({"edificio": edificio, "titulo": edificio.nombre, "reglamento": reglamentos[edificio.pk]})

    edificio_id = _entero(request.GET.get("edificio"))
    actual = next((p for p in pestanas if p["edificio"] and p["edificio"].pk == edificio_id), pestanas[0])
    reglamento = actual["reglamento"]
    vigente = reglamento.vigente() if reglamento else None
    bloques = estructurar(vigente.texto) if vigente else []
    editar = puede_editar(perfil, condominio.pk)

    return render(request, "reglamentos/lector.html", {
        "condominios": condominios,
        "condominio": condominio,
        "pestanas": pestanas,
        "actual": actual,
        "reglamento": reglamento,
        "version": vigente,
        "bloques": bloques,
        "indice": indice(bloques),
        "puede_editar": editar,
        "edificios_sin_reglas": [e for e in edificios if e.pk not in reglamentos] if editar else [],
        # Para el residente: cuáles de sus edificios no tienen reglas propias (solo informativo)
        "es_staff": perfil.rol in ("Super Administrador", "Administrador", "Gestor"),
    })


# ------------------------------------------------------------------ editor
@login_required
def editar(request, condominio_id):
    perfil = _perfil(request)
    condominio = get_object_or_404(Condominio, pk=condominio_id)
    if not puede_editar(perfil, condominio.pk):
        messages.error(request, "Solo la administración puede modificar el reglamento.")
        return redirect(_url_lector(condominio.pk))

    edificio = None
    edificio_id = _entero(request.GET.get("edificio") or request.POST.get("edificio"))
    if edificio_id:
        edificio = get_object_or_404(Edificio, pk=edificio_id, condominio=condominio)
    reglamento = Reglamento.objects.filter(condominio=condominio, edificio=edificio).first()
    vigente = reglamento.vigente() if reglamento else None

    texto = vigente.texto if vigente else ""
    nota = ""
    errores = []
    if request.method == "POST":
        texto = (request.POST.get("texto") or "").replace("\r\n", "\n").strip()
        nota = " ".join((request.POST.get("nota") or "").split())[:200]
        archivo = request.FILES.get("archivo")
        quitar_archivo = request.POST.get("quitar_archivo") == "on"
        if not texto:
            errores.append("Escribe el texto del reglamento o cárgalo desde un archivo.")
        elif len(texto) > MAX_CARACTERES:
            errores.append("El texto es demasiado largo (máximo 500.000 caracteres).")
        if archivo:
            try:
                validar_archivo(archivo)
            except ErrorArchivo as error:
                errores.append(str(error))
        sin_cambios = (
            vigente and not archivo and not quitar_archivo and texto == vigente.texto
        )
        if not errores and sin_cambios:
            messages.info(request, "No hubo cambios: el reglamento sigue igual.")
            return redirect(_url_lector(condominio.pk, edificio.pk if edificio else None))
        if not errores:
            try:
                with transaction.atomic():
                    reglamento, _ = Reglamento.objects.get_or_create(condominio=condominio, edificio=edificio)
                    ultimo = reglamento.versiones.select_for_update().order_by("-numero").first()
                    nueva = VersionReglamento(
                        reglamento=reglamento, numero=(ultimo.numero + 1) if ultimo else 1,
                        texto=texto, nota=nota, autor=perfil,
                    )
                    if archivo:
                        nueva.archivo = archivo
                        nueva.nombre_archivo = archivo.name[:255]
                    elif ultimo and ultimo.archivo and not quitar_archivo:
                        # Solo cambió el texto: se mantiene el mismo documento original.
                        nueva.archivo = ultimo.archivo.name
                        nueva.nombre_archivo = ultimo.nombre_archivo
                    nueva.save()
                    alcance = f"{edificio.nombre}" if edificio else "Reglamento general del condominio"
                    HistorialAdministrativo.objects.create(
                        actor=perfil,
                        condominio=condominio,
                        accion=(
                            HistorialAdministrativo.Accion.CREAR
                            if ultimo is None
                            else HistorialAdministrativo.Accion.ACTUALIZAR
                        ),
                        modelo="Reglamento",
                        objeto_id=str(reglamento.pk),
                        objeto=f"{alcance} · versión {nueva.numero}"[:180],
                        campos=[
                            {"campo": "Alcance", "antes": "—", "despues": alcance},
                            {
                                "campo": "Versión",
                                "antes": str(ultimo.numero) if ultimo else "—",
                                "despues": str(nueva.numero),
                            },
                            {"campo": "Nota de publicación", "antes": "—", "despues": nota or "Sin nota"},
                            {
                                "campo": "Documento de respaldo",
                                "antes": "—",
                                "despues": nueva.nombre_archivo or "Sin archivo adjunto",
                            },
                        ],
                    )
            except IntegrityError:
                errores.append("Otra persona publicó una versión al mismo tiempo. Revisa el texto y vuelve a publicar.")
            else:
                messages.success(
                    request,
                    f"Se publicó la versión {nueva.numero} de {reglamento.titulo.lower()}. "
                    "Los residentes recibirán un aviso.",
                )
                return redirect(_url_lector(condominio.pk, edificio.pk if edificio else None))

    return render(request, "reglamentos/editar.html", {
        "condominio": condominio,
        "edificio": edificio,
        "reglamento": reglamento,
        "vigente": vigente,
        "texto": texto,
        "nota": nota,
        "errores": errores,
        "siguiente": (vigente.numero + 1) if vigente else 1,
        "titulo": f"Reglas del {edificio.nombre}" if edificio else "Reglamento de copropiedad",
        "plantilla": None if edificio else plantilla_base(condominio),
    })


def plantilla_base(condominio):
    """Reglamento interno de convivencia de ejemplo, listo para adaptar (reglamentos/reglamento_base.txt)."""
    ruta = os.path.join(os.path.dirname(__file__), "reglamento_base.txt")
    try:
        with open(ruta, encoding="utf-8") as archivo:
            return archivo.read().replace("{condominio}", condominio.nombre).strip()
    except OSError:
        return None


@login_required
@require_POST
def extraer(request):
    """Recibe un archivo y devuelve su texto (lo usa el editor antes de publicar)."""
    perfil = _perfil(request)
    if not perfil or perfil.rol not in ("Super Administrador", "Administrador"):
        return JsonResponse({"error": "No tienes permiso para cargar el reglamento."}, status=403)
    archivo = request.FILES.get("archivo")
    if not archivo:
        return JsonResponse({"error": "Selecciona un archivo."}, status=400)
    try:
        texto, aviso = extraer_texto(archivo)
    except ErrorArchivo as error:
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse({"texto": texto, "aviso": aviso})


# ------------------------------------------------------------------ historial
def _reglamento_visible(request, reglamento):
    if not puede_ver(_perfil(request), reglamento):
        raise Http404


@login_required
def historial(request, reglamento_id):
    reglamento = get_object_or_404(Reglamento.objects.select_related("condominio", "edificio"), pk=reglamento_id)
    _reglamento_visible(request, reglamento)
    versiones = reglamento.versiones.select_related("autor")
    return render(request, "reglamentos/historial.html", {
        "reglamento": reglamento, "versiones": versiones, "vigente": versiones.first(),
        "volver": _url_lector(reglamento.condominio_id, reglamento.edificio_id),
    })


@login_required
def version(request, version_id):
    version = get_object_or_404(
        VersionReglamento.objects.select_related("reglamento__condominio", "reglamento__edificio", "autor"),
        pk=version_id,
    )
    reglamento = version.reglamento
    _reglamento_visible(request, reglamento)
    bloques = estructurar(version.texto)
    return render(request, "reglamentos/version.html", {
        "reglamento": reglamento, "version": version, "bloques": bloques, "indice": indice(bloques),
        "es_vigente": version.pk == reglamento.vigente().pk,
        "volver": reverse("reglamentos:historial", args=[reglamento.pk]),
    })


@login_required
def archivo(request, version_id):
    """El original no se publica en /media: solo lo descarga quien puede ver el reglamento."""
    version = get_object_or_404(VersionReglamento.objects.select_related("reglamento"), pk=version_id)
    if not puede_ver(_perfil(request), version.reglamento):
        return HttpResponseForbidden("No tienes acceso a este documento.")
    if not version.archivo:
        raise Http404
    try:
        f = version.archivo.open("rb")
    except FileNotFoundError:
        raise Http404
    nombre = version.nombre_archivo or "reglamento"
    tipo = mimetypes.guess_type(nombre)[0] or "application/octet-stream"
    # El PDF se abre en el navegador; Word y texto se descargan
    return FileResponse(f, as_attachment=tipo != "application/pdf", filename=nombre, content_type=tipo)
