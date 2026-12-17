import logging
import os
import re
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core.models import AreaComun, Condominio
from core.paginacion import paginar
from .models import DocumentoMantenimiento, ElementoMantenimiento, RegistroMantenimiento
from .servicios import sincronizar_cierre_mantenimiento
from .validators import validar_documento


ROLES_PERMITIDOS = ("Super Administrador", "Administrador", "Gestor")
TIPOS_DOCUMENTO = DocumentoMantenimiento.Tipo.choices


logger = logging.getLogger(__name__)

FECHA_MINIMA = date(2000, 1, 1)
MAX_TEXTO_LARGO = 5000
ETIQUETAS = {
    "categoria": "Categoría", "nombre": "Nombre", "ubicacion": "Ubicación",
    "empresa_actual": "Empresa", "telefono_actual": "Teléfono", "correo_actual": "Correo",
    "notas": "Notas", "empresa": "Empresa", "telefono_empresa": "Teléfono de la empresa",
    "descripcion": "Descripción", "detalle_cierre": "Trabajo realizado", "fecha": "Fecha",
    "proximo_mantenimiento": "Próximo mantenimiento", "tipo_mantenimiento": "Tipo de mantenimiento",
    "estado": "Estado", "nombre_documento": "Nombre del documento", "archivo": "Documento",
}


def perfil_actual(request):
    # Un usuario de Django sin perfil (ej. creado con createsuperuser) no debe provocar un error 500
    return getattr(request.user, "usuario", None)


def mensajes_de_validacion(error, omitir=()):
    """Convierte un ValidationError en mensajes claros que dicen a qué campo se refieren."""
    if not hasattr(error, "error_dict"):
        return list(error.messages)
    mensajes = []
    for campo, lista in error.message_dict.items():
        if campo in omitir:
            continue
        etiqueta = ETIQUETAS.get(campo)
        for mensaje in lista:
            mensaje = re.sub(
                r"^Asegúrese de que este valor tenga menos de (\d+) caracteres \(tiene (\d+)\)\.$",
                r"admite hasta \1 caracteres (escribiste \2).", mensaje,
            )
            # Si el mensaje ya nombra el campo ("El teléfono no tiene…"), no se repite la etiqueta
            nombra_campo = etiqueta and etiqueta.split()[0].lower() in mensaje[:30].lower()
            if etiqueta and campo != NON_FIELD_ERRORS and not nombra_campo:
                mensaje = f"{etiqueta}: {mensaje}"
            mensajes.append(mensaje)
    return mensajes


def _errores_de_campos(elemento, ya_reportados):
    """Valida los campos del equipo para mostrar todos los problemas de una vez (sin guardar)."""
    # Los campos vacíos ya tienen su propio mensaje; aquí se revisan largos, teléfono y correo
    vacios = [campo for campo in ("categoria", "nombre") if not getattr(elemento, campo).strip()]
    try:
        elemento.full_clean(exclude=["condominio"] + vacios, validate_unique=False, validate_constraints=False)
    except ValidationError as error:
        return [m for m in mensajes_de_validacion(error, omitir=vacios) if m not in ya_reportados]
    return []


def fecha_maxima():
    hoy = timezone.localdate()
    try:
        return hoy.replace(year=hoy.year + 10)
    except ValueError:  # 29 de febrero
        return hoy.replace(year=hoy.year + 10, day=28)


def leer_fecha(texto, descripcion, errores, obligatoria=True):
    """Lee una fecha AAAA-MM-DD y revisa que esté en un rango razonable (2000 a 10 años más)."""
    texto = (texto or "").strip()
    if not texto:
        if obligatoria:
            errores.append(f"Indica {descripcion}.")
        return None
    try:
        valor = date.fromisoformat(texto)
    except ValueError:
        errores.append(f"{descripcion[:1].upper()}{descripcion[1:]} no es una fecha válida.")
        return None
    maxima = fecha_maxima()
    if not FECHA_MINIMA <= valor <= maxima:
        errores.append(
            f"{descripcion[:1].upper()}{descripcion[1:]} debe estar entre el "
            f"{FECHA_MINIMA:%d/%m/%Y} y el {maxima:%d/%m/%Y}."
        )
        return None
    return valor


def revisar_largo(valor, etiqueta, errores, maximo=MAX_TEXTO_LARGO):
    if len(valor) > maximo:
        errores.append(f"{etiqueta}: admite hasta {maximo:,} caracteres (escribiste {len(valor):,}).".replace(",", "."))


def nombre_repetido(condominio, nombre, excluir=None):
    """Ya existe un equipo con ese nombre en el condominio (sin importar mayúsculas)."""
    if not condominio or not nombre:
        return False
    existentes = ElementoMantenimiento.objects.filter(condominio=condominio, nombre__iexact=nombre)
    if excluir is not None:
        existentes = existentes.exclude(pk=excluir.pk)
    return existentes.exists()


def condominios_visibles(usuario):
    return usuario.condominios_asignados().filter(activo=True).order_by("nombre")


def elementos_visibles(usuario):
    elementos = ElementoMantenimiento.objects.select_related("condominio", "creado_por").prefetch_related(
        "registros__documentos", "registros__creado_por"
    )
    if usuario.rol == "Super Administrador":
        return elementos
    condominios = condominios_visibles(usuario)
    if not condominios.exists():
        return elementos.none()
    return elementos.filter(condominio__in=condominios)


def puede_usar_modulo(usuario):
    return bool(usuario and usuario.activo and usuario.rol in ROLES_PERMITIDOS)


def contexto_elemento_form(usuario, datos=None, errores=None, elemento=None):
    condominios = condominios_visibles(usuario)
    return {
        "usuario_actual": usuario,
        "condominios": condominios,
        "datos": datos or {},
        "errores": errores or [],
        "elemento": elemento,
        "condominio_unico": condominios.count() == 1,
        "max_texto": MAX_TEXTO_LARGO,
        "categorias_existentes": sorted(
            set(elementos_visibles(usuario).values_list("categoria", flat=True)), key=str.casefold
        ),
    }


def seguimiento(proximo, hoy):
    """Estado de seguimiento de un equipo según su próxima mantención (para pintar la etiqueta)."""
    if not proximo:
        return {"clase": "sin", "texto": "Sin próxima fecha"}
    dias = (proximo - hoy).days
    if dias < 0:
        return {"clase": "vencido", "texto": f"Vencido hace {-dias} día{'s' if dias != -1 else ''}"}
    if dias == 0:
        return {"clase": "proximo", "texto": "Toca hoy"}
    if dias <= 7:
        return {"clase": "proximo", "texto": f"En {dias} día{'s' if dias != 1 else ''}"}
    return {"clase": "ok", "texto": "Al día"}


def proxima_fecha(registros):
    """Misma regla que la lista: visita pendiente más antigua o, si no hay, la indicada en el último completado."""
    pendientes = [r.fecha for r in registros if r.estado != RegistroMantenimiento.Estado.COMPLETADO]
    if pendientes:
        return min(pendientes)
    completado = next((r for r in registros if r.estado == RegistroMantenimiento.Estado.COMPLETADO), None)
    return completado.proximo_mantenimiento if completado else None


@login_required
def lista(request):
    usuario = perfil_actual(request)
    if not puede_usar_modulo(usuario):
        return redirect("inicio")

    condominios = condominios_visibles(usuario)
    if usuario.rol != "Super Administrador" and not condominios.exists():
        messages.error(request, "Tu cuenta todavía no tiene un condominio asignado.")
        return redirect("inicio")

    hoy = timezone.localdate()
    elementos = elementos_visibles(usuario)
    condominio_id = request.GET.get("condominio", "").strip()
    if condominio_id and not condominio_id.isdigit():
        condominio_id = ""  # un valor inválido en la URL no debe tumbar la página
    if condominio_id:
        elementos = elementos.filter(condominio_id=condominio_id)
        if not condominios.filter(pk=condominio_id).exists() and usuario.rol != "Super Administrador":
            elementos = elementos.none()
            condominio_id = ""
    registro_reciente = RegistroMantenimiento.objects.filter(elemento_id=OuterRef("pk")).order_by("-fecha", "-pk")
    programado = RegistroMantenimiento.objects.filter(
        elemento_id=OuterRef("pk"),
        estado__in=(RegistroMantenimiento.Estado.PROGRAMADO, RegistroMantenimiento.Estado.EN_CURSO),
        fecha__gte=hoy,
    ).order_by("fecha", "pk")
    pendiente = RegistroMantenimiento.objects.filter(
        elemento_id=OuterRef("pk"),
        estado__in=(RegistroMantenimiento.Estado.PROGRAMADO, RegistroMantenimiento.Estado.EN_CURSO),
    ).order_by("fecha", "pk")
    completado = RegistroMantenimiento.objects.filter(
        elemento_id=OuterRef("pk"), estado=RegistroMantenimiento.Estado.COMPLETADO,
    ).order_by("-fecha", "-pk")
    # Próxima mantención: la visita pendiente más antigua (si quedó atrasada, cuenta como vencida);
    # si no hay pendientes, la fecha que se indicó al completar el último servicio.
    elementos = elementos.annotate(
        proximo_mantenimiento=Coalesce(
            Subquery(pendiente.values("fecha")[:1]),
            Subquery(completado.values("proximo_mantenimiento")[:1]),
        ),
        ultimo_servicio=Subquery(completado.values("fecha")[:1]),
        ultimo_estado=Subquery(registro_reciente.values("estado")[:1]),
        proxima_programada=Subquery(programado.values("fecha")[:1]),
    )
    # Contadores del encabezado: se calculan antes de aplicar los filtros de seguimiento
    resumen = {
        "total": elementos.count(),
        "vencidos": elementos.filter(proximo_mantenimiento__lt=hoy).count(),
        "proximos": elementos.filter(proximo_mantenimiento__gte=hoy, proximo_mantenimiento__lte=hoy + timedelta(days=7)).count(),
        "programadas": elementos.filter(proxima_programada__isnull=False).count(),
    }
    categoria = request.GET.get("categoria", "").strip()
    if categoria:
        elementos = elementos.filter(categoria__iexact=categoria)
    busqueda = " ".join(request.GET.get("q", "").split())[:100]
    if busqueda:
        elementos = elementos.filter(
            Q(nombre__icontains=busqueda) | Q(ubicacion__icontains=busqueda) | Q(empresa_actual__icontains=busqueda)
        )
    alerta = request.GET.get("alerta", "").strip()
    if alerta == "vencidos":
        elementos = elementos.filter(proximo_mantenimiento__lt=hoy)
    elif alerta == "proximos":
        elementos = elementos.filter(proximo_mantenimiento__gte=hoy, proximo_mantenimiento__lte=hoy + timedelta(days=7))
    elif alerta == "programadas":
        elementos = elementos.filter(proxima_programada__isnull=False)
    else:
        alerta = ""
    paginacion = paginar(request, elementos.order_by("categoria", "nombre", "pk"))
    elementos = paginacion["page_obj"]
    for elemento in elementos.object_list:
        elemento.vencido = bool(elemento.proximo_mantenimiento and elemento.proximo_mantenimiento < hoy)
        elemento.seguimiento = seguimiento(elemento.proximo_mantenimiento, hoy)
    categorias = sorted(set(elementos_visibles(usuario).values_list("categoria", flat=True)), key=str.casefold)

    return render(request, "mantenimientos/lista.html", {
        "usuario_actual": usuario,
        "elementos": elementos,
        "condominios": condominios,
        "condominio_filtro": condominio_id,
        "categorias": categorias,
        "categoria_filtro": categoria,
        "alerta_filtro": alerta,
        "busqueda": busqueda,
        "resumen": resumen,
        "hay_filtros": bool(condominio_id or categoria or alerta or busqueda),
        **paginacion,
    })


@login_required
def crear_elemento(request):
    usuario = perfil_actual(request)
    if not puede_usar_modulo(usuario):
        return redirect("inicio")
    condominios = condominios_visibles(usuario)
    errores = []
    datos = request.POST if request.method == "POST" else {}

    if request.method == "POST":
        try:
            condominio_id = int(request.POST.get("condominio", ""))
        except (TypeError, ValueError):
            condominio_id = None
        condominio = Condominio.objects.filter(pk=condominio_id, activo=True).first() if condominio_id else None
        if usuario.rol != "Super Administrador" and (not condominio or not usuario.puede_acceder_condominio(condominio.pk)):
            errores.append("Selecciona un condominio al que tengas acceso.")
        elif usuario.rol == "Super Administrador" and not condominio:
            errores.append("Selecciona un condominio.")

        categoria = request.POST.get("categoria", "").strip()
        nombre = request.POST.get("nombre", "").strip()
        ubicacion = request.POST.get("ubicacion", "").strip()
        empresa = request.POST.get("empresa_actual", "").strip()
        telefono = request.POST.get("telefono_actual", "").strip()
        correo = request.POST.get("correo_actual", "").strip()
        notas = request.POST.get("notas", "").strip()
        if not categoria:
            errores.append("Escribe una categoría, por ejemplo piscina o ascensor.")
        if not nombre:
            errores.append("Indica el equipo o servicio, por ejemplo ascensor torre norte.")
        revisar_largo(notas, "Notas", errores)
        if condominio and nombre_repetido(condominio, " ".join(nombre.split())):
            errores.append(f"Ya existe un equipo o servicio llamado «{nombre}» en este condominio. Usa otro nombre o edita el existente.")

        elemento = ElementoMantenimiento(
            condominio=condominio,
            categoria=categoria,
            nombre=nombre,
            ubicacion=ubicacion,
            empresa_actual=empresa,
            telefono_actual=telefono,
            correo_actual=correo,
            notas=notas,
            creado_por=usuario,
        )
        if errores:
            errores.extend(_errores_de_campos(elemento, errores))
        else:
            try:
                elemento.full_clean()
                elemento.save()
            except ValidationError as error:
                errores.extend(mensajes_de_validacion(error))
            except IntegrityError:
                errores.append(f"Ya existe un equipo o servicio llamado «{nombre}» en este condominio.")
            else:
                messages.success(request, "Se agregó al registro de mantenimiento.")
                return redirect("mantenimientos:detalle", elemento_id=elemento.pk)

    return render(request, "mantenimientos/elemento_form.html", contexto_elemento_form(
        usuario, datos, errores
    ))


@login_required
def editar_elemento(request, elemento_id):
    usuario = perfil_actual(request)
    if not puede_usar_modulo(usuario):
        return redirect("inicio")
    elemento = get_object_or_404(elementos_visibles(usuario), pk=elemento_id)
    errores = []
    datos = request.POST if request.method == "POST" else {
        "categoria": elemento.categoria,
        "nombre": elemento.nombre,
        "ubicacion": elemento.ubicacion,
        "empresa_actual": elemento.empresa_actual,
        "telefono_actual": elemento.telefono_actual,
        "correo_actual": elemento.correo_actual,
        "notas": elemento.notas,
    }
    if request.method == "POST":
        categoria = request.POST.get("categoria", "").strip()
        nombre = request.POST.get("nombre", "").strip()
        if not categoria:
            errores.append("Escribe una categoría, por ejemplo piscina o ascensor.")
        if not nombre:
            errores.append("Indica el equipo o servicio.")
        revisar_largo(request.POST.get("notas", "").strip(), "Notas", errores)
        if nombre_repetido(elemento.condominio, " ".join(nombre.split()), excluir=elemento):
            errores.append(f"Ya existe otro equipo o servicio llamado «{nombre}» en este condominio.")
        elemento.categoria = categoria
        elemento.nombre = nombre
        elemento.ubicacion = request.POST.get("ubicacion", "").strip()
        elemento.empresa_actual = request.POST.get("empresa_actual", "").strip()
        elemento.telefono_actual = request.POST.get("telefono_actual", "").strip()
        elemento.correo_actual = request.POST.get("correo_actual", "").strip()
        elemento.notas = request.POST.get("notas", "").strip()
        if errores:
            errores.extend(_errores_de_campos(elemento, errores))
            elemento.refresh_from_db()  # no dejar el objeto con datos inválidos en memoria
        else:
            try:
                elemento.full_clean()
                elemento.save()
            except ValidationError as error:
                errores.extend(mensajes_de_validacion(error))
            except IntegrityError:
                errores.append(f"Ya existe otro equipo o servicio llamado «{nombre}» en este condominio.")
            else:
                messages.success(request, "Se actualizaron los datos del equipo o servicio.")
                return redirect("mantenimientos:detalle", elemento_id=elemento.pk)
    return render(request, "mantenimientos/elemento_form.html", contexto_elemento_form(
        usuario, datos, errores, elemento
    ))


@login_required
def detalle(request, elemento_id):
    usuario = perfil_actual(request)
    if not puede_usar_modulo(usuario):
        return redirect("inicio")
    elemento = get_object_or_404(elementos_visibles(usuario), pk=elemento_id)
    errores = []
    if request.method == "POST":
        fecha_texto = request.POST.get("fecha", "").strip()
        proxima_texto = request.POST.get("proximo_mantenimiento", "").strip()
        descripcion = request.POST.get("descripcion", "").strip()
        tipo_mantenimiento = request.POST.get("tipo_mantenimiento", "").strip()
        estado = request.POST.get("estado", RegistroMantenimiento.Estado.PROGRAMADO)
        area_id = request.POST.get("area_comun", "").strip()
        detalle_cierre = request.POST.get("detalle_cierre", "").strip()
        empresa = request.POST.get("empresa", "").strip()
        telefono = request.POST.get("telefono_empresa", "").strip()
        archivos = request.FILES.getlist("documentos")
        tipo_documento = request.POST.get("tipo_documento", DocumentoMantenimiento.Tipo.OTRO)
        nombre_documento = request.POST.get("nombre_documento", "").strip()

        fecha = leer_fecha(fecha_texto, "la fecha del mantenimiento", errores)
        proxima = leer_fecha(proxima_texto, "la próxima fecha de mantenimiento", errores, obligatoria=False)
        revisar_largo(descripcion, "Descripción", errores)
        revisar_largo(detalle_cierre, "Trabajo realizado", errores)
        if fecha and proxima and proxima < fecha:
            errores.append("La próxima fecha debe ser igual o posterior a la fecha de este servicio.")
        if estado not in RegistroMantenimiento.Estado.values:
            errores.append("Selecciona un estado válido.")
        if not descripcion:
            errores.append("Describe el mantenimiento programado o el trabajo realizado.")
        if tipo_mantenimiento not in (
            RegistroMantenimiento.TipoMantenimiento.PREVENTIVO,
            RegistroMantenimiento.TipoMantenimiento.CORRECTIVO,
        ):
            errores.append("Indica si el mantenimiento es preventivo o correctivo.")
        if estado == RegistroMantenimiento.Estado.COMPLETADO and not detalle_cierre:
            errores.append("Al completar el mantenimiento, indica qué trabajo se realizó.")
        area_comun = None
        if area_id:
            try:
                area_comun = AreaComun.objects.get(pk=int(area_id), condominio=elemento.condominio)
            except (AreaComun.DoesNotExist, ValueError):
                errores.append("Selecciona un área común válida de este condominio.")
        if tipo_documento not in DocumentoMantenimiento.Tipo.values:
            errores.append("Selecciona un tipo de documento válido.")
        if len(nombre_documento) > 150:
            errores.append("El nombre del documento no puede superar 150 caracteres.")
        if len(archivos) > 10:
            errores.append("Puedes adjuntar hasta 10 documentos en cada registro.")
        for archivo in archivos:
            try:
                validar_documento(archivo)
            except ValidationError as error:
                errores.extend(error.messages)

        if not errores:
            registro = RegistroMantenimiento(
                elemento=elemento,
                tipo_mantenimiento=tipo_mantenimiento,
                fecha=fecha,
                descripcion=descripcion,
                estado=estado,
                area_comun=area_comun,
                detalle_cierre=detalle_cierre,
                empresa=empresa,
                telefono_empresa=telefono,
                proximo_mantenimiento=proxima,
                creado_por=usuario,
            )
            try:
                registro.full_clean()
                # Todo o nada: si falla un documento o el disco, no queda el registro a medias
                with transaction.atomic():
                    registro.save()
                    reservas_canceladas = sincronizar_cierre_mantenimiento(registro, actor=usuario)
                    for archivo in archivos:
                        documento = DocumentoMantenimiento(
                            registro=registro,
                            tipo=tipo_documento,
                            nombre=nombre_documento or os.path.basename(archivo.name)[:150],
                            archivo=archivo,
                            subido_por=usuario,
                        )
                        documento.full_clean()
                        documento.save()
                    if empresa or telefono:
                        # Se usa el teléfono ya normalizado por el registro (+569…)
                        elemento.empresa_actual = registro.empresa
                        elemento.telefono_actual = registro.telefono_empresa
                        elemento.save(update_fields=["empresa_actual", "telefono_actual", "actualizado"])
            except ValidationError as error:
                registro.pk = None
                errores.extend(mensajes_de_validacion(error))
            except OSError:
                registro.pk = None
                logger.exception("No se pudieron guardar los documentos del mantenimiento")
                errores.append("No se pudieron guardar los documentos adjuntos. No se registró el mantenimiento; inténtalo de nuevo.")
            else:
                texto = "Se guardó el mantenimiento y sus documentos."
                if reservas_canceladas:
                    texto += f" Se cancelaron {reservas_canceladas} reserva(s) del área y se notificó a sus residentes."
                messages.success(request, texto)
                return redirect("mantenimientos:detalle", elemento_id=elemento.pk)

    registros = list(
        elemento.registros.select_related("creado_por", "area_comun", "cierre_reserva_area").prefetch_related("documentos")
    )
    hoy = timezone.localdate()
    proximo = proxima_fecha(registros)
    return render(request, "mantenimientos/detalle.html", {
        "usuario_actual": usuario,
        "elemento": elemento,
        "registros": registros,
        "proximo": proximo,
        "seguimiento": seguimiento(proximo, hoy),
        "ultimo_completado": next((r for r in registros if r.estado == RegistroMantenimiento.Estado.COMPLETADO), None),
        "pendientes": sum(1 for r in registros if r.estado != RegistroMantenimiento.Estado.COMPLETADO),
        # El formulario parte cerrado; se abre si hubo errores o si se pidió con ?registrar=1
        "abrir_formulario": bool(errores) or request.GET.get("registrar") == "1" or not registros,
        "areas_comunes": AreaComun.objects.filter(condominio=elemento.condominio, activo=True).order_by("nombre"),
        "errores": errores,
        "datos": request.POST if request.method == "POST" else {
            "empresa": elemento.empresa_actual,
            "telefono_empresa": elemento.telefono_actual,
        },
        "tipos_documento": TIPOS_DOCUMENTO,
        "estados_mantenimiento": RegistroMantenimiento.Estado.choices,
        "tipos_mantenimiento": (
            (RegistroMantenimiento.TipoMantenimiento.PREVENTIVO, "Preventivo"),
            (RegistroMantenimiento.TipoMantenimiento.CORRECTIVO, "Correctivo"),
        ),
        "hoy": timezone.localdate().isoformat(),
        "fecha_min": FECHA_MINIMA.isoformat(),
        "fecha_max": fecha_maxima().isoformat(),
        "max_texto": MAX_TEXTO_LARGO,
    })


@login_required
def editar_registro(request, registro_id):
    usuario = perfil_actual(request)
    if not puede_usar_modulo(usuario):
        return redirect("inicio")
    registro = get_object_or_404(
        RegistroMantenimiento.objects.select_related("elemento"),
        pk=registro_id, elemento__in=elementos_visibles(usuario),
    )
    if registro.estado == RegistroMantenimiento.Estado.COMPLETADO:
        messages.error(request, "Los registros completados se conservan como historial y no se pueden editar.")
        return redirect("mantenimientos:detalle", elemento_id=registro.elemento_id)
    errores = []
    datos = request.POST if request.method == "POST" else {
        "fecha": registro.fecha.isoformat(), "estado": registro.estado,
        "area_comun": str(registro.area_comun_id or ""),
        "tipo_mantenimiento": registro.tipo_mantenimiento,
        "proximo_mantenimiento": registro.proximo_mantenimiento.isoformat() if registro.proximo_mantenimiento else "",
        "empresa": registro.empresa, "telefono_empresa": registro.telefono_empresa,
        "descripcion": registro.descripcion, "detalle_cierre": registro.detalle_cierre,
    }
    if request.method == "POST":
        fecha = leer_fecha(request.POST.get("fecha"), "la fecha del mantenimiento", errores)
        proxima = leer_fecha(request.POST.get("proximo_mantenimiento"), "la próxima fecha de mantenimiento", errores, obligatoria=False)
        estado = request.POST.get("estado", "")
        area_id = request.POST.get("area_comun", "").strip()
        tipo_mantenimiento = request.POST.get("tipo_mantenimiento", "").strip()
        descripcion = request.POST.get("descripcion", "").strip()
        detalle_cierre = request.POST.get("detalle_cierre", "").strip()
        if estado not in RegistroMantenimiento.Estado.values:
            errores.append("Selecciona un estado válido.")
        if tipo_mantenimiento not in (
            RegistroMantenimiento.TipoMantenimiento.PREVENTIVO,
            RegistroMantenimiento.TipoMantenimiento.CORRECTIVO,
        ):
            errores.append("Indica si el mantenimiento es preventivo o correctivo.")
        if not descripcion:
            errores.append("Describe el mantenimiento.")
        revisar_largo(descripcion, "Descripción", errores)
        revisar_largo(detalle_cierre, "Trabajo realizado", errores)
        if estado == RegistroMantenimiento.Estado.COMPLETADO and not detalle_cierre:
            errores.append("Para completar el mantenimiento, indica el trabajo realizado.")
        area_comun = None
        if area_id:
            try:
                area_comun = AreaComun.objects.get(pk=int(area_id), condominio=registro.elemento.condominio)
            except (AreaComun.DoesNotExist, ValueError):
                errores.append("Selecciona un área común válida de este condominio.")
        if fecha and proxima and proxima < fecha:
            errores.append("La próxima fecha debe ser igual o posterior a la fecha del mantenimiento.")
        if not errores:
            registro.fecha = fecha
            registro.area_comun = area_comun
            registro.tipo_mantenimiento = tipo_mantenimiento
            registro.proximo_mantenimiento = proxima
            registro.estado = estado
            registro.descripcion = descripcion
            registro.detalle_cierre = detalle_cierre
            registro.empresa = request.POST.get("empresa", "").strip()
            registro.telefono_empresa = request.POST.get("telefono_empresa", "").strip()
            try:
                registro.full_clean()
            except ValidationError as error:
                errores.extend(mensajes_de_validacion(error))
            else:
                with transaction.atomic():
                    registro.save()
                    reservas_canceladas = sincronizar_cierre_mantenimiento(registro, actor=usuario)
                texto = "Se actualizaron los datos del mantenimiento."
                if reservas_canceladas:
                    texto += f" Se cancelaron {reservas_canceladas} reserva(s) del área y se notificó a sus residentes."
                messages.success(request, texto)
                return redirect("mantenimientos:detalle", elemento_id=registro.elemento_id)
    return render(request, "mantenimientos/registro_form.html", {
        "registro": registro, "datos": datos, "errores": errores,
        "estados": RegistroMantenimiento.Estado.choices,
        "tipos_mantenimiento": (
            (RegistroMantenimiento.TipoMantenimiento.PREVENTIVO, "Preventivo"),
            (RegistroMantenimiento.TipoMantenimiento.CORRECTIVO, "Correctivo"),
        ),
        "areas_comunes": AreaComun.objects.filter(condominio=registro.elemento.condominio, activo=True).order_by("nombre"),
        "fecha_min": FECHA_MINIMA.isoformat(),
        "fecha_max": fecha_maxima().isoformat(),
        "max_texto": MAX_TEXTO_LARGO,
    })


@login_required
def descargar_documento(request, documento_id):
    usuario = perfil_actual(request)
    if not puede_usar_modulo(usuario):
        return redirect("inicio")
    documento = get_object_or_404(
        DocumentoMantenimiento.objects.select_related("registro__elemento__condominio"),
        pk=documento_id,
    )
    if not elementos_visibles(usuario).filter(pk=documento.registro.elemento_id).exists():
        messages.error(request, "No tienes acceso a este documento.")
        return redirect("mantenimientos:lista")
    try:
        archivo = documento.archivo.open("rb")
    except (FileNotFoundError, OSError, ValueError):
        logger.warning("Documento de mantenimiento %s sin archivo en disco", documento.pk)
        messages.error(request, "No se encontró el archivo de este documento. Puede haberse eliminado del servidor; vuelve a subirlo.")
        return redirect("mantenimientos:detalle", elemento_id=documento.registro.elemento_id)
    nombre = documento.nombre or os.path.basename(documento.archivo.name)
    if not os.path.splitext(nombre)[1]:
        nombre += os.path.splitext(documento.archivo.name)[1]  # conservar la extensión al descargar
    return FileResponse(archivo, as_attachment=True, filename=nombre)
