from collections import Counter
import json
import logging
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from datetime import time, datetime, timedelta, date

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.conf import settings
from django.core.mail import EmailMessage
from django.contrib.auth.models import User
from django.urls import reverse
from .enlaces import base_publica
from django.contrib.auth.views import (PasswordResetView,PasswordResetDoneView,PasswordResetConfirmView,PasswordResetCompleteView,)
from django.urls import reverse_lazy
from django.db import transaction
from django.db.models import Count, OuterRef, Prefetch, Q, Subquery, Sum, Value
from django.db.models.functions import Replace
from django.core.exceptions import ValidationError
from django.http import HttpResponseForbidden, JsonResponse
from django.views.decorators.http import require_GET
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from launch.guards import setup_disponible
from launch.ciudades import ciudades_chile
from launch.forms import MAX_VIVIENDAS_POR_PISO
from tickets.models import Ticket
from notis.models import Notification
from anuncios.models import AnuncioOficial, AnuncioResidente
from gastos_comunes.models import Periodo, Liquidacion, PagoRegistrado
from gastos_comunes.services import esta_en_mora, saldos_acumulados, resumen_mora
from visitas.models import Visita
from mantenimientos.models import ElementoMantenimiento, RegistroMantenimiento
from .paginacion import paginar
from invitaciones.models import Invitacion
from .servicios import agregar_edificios, cancelar_reservas_fuera_de_horario
from mantenimientos.models import CierreAreaComun
from mantenimientos.servicios import crear_cierre_area

from .validators import *
from .numeracion import FORMATOS_CORTOS, MAX_VIVIENDAS_COMPACTO, nombre_edificio
from .models import *
from .forms import FormularioContacto

logger = logging.getLogger(__name__)


# ============================== FUNCIONES AUXILIARES ==============================

def obtener_usuario(request):
    return request.user.usuario


def pagina_no_encontrada(request, exception):
    """Muestra una página amigable cuando la URL solicitada no existe."""
    return render(request, "core/404.html", status=404)


def tiene_rol(usuario, *roles):
    return usuario.rol in roles


def es_super_administrador(usuario):
    return tiene_rol(usuario, "Super Administrador")


def es_administrador(usuario):
    return tiene_rol(usuario, "Administrador")


def es_gestor(usuario):
    return tiene_rol(usuario, "Gestor")


def es_residente(usuario):
    return tiene_rol(usuario, "Residente")


def puede_gestionar_usuarios(usuario):
    return tiene_rol(usuario, "Super Administrador", "Administrador")


def puede_gestionar_condominio(usuario):
    return tiene_rol(usuario, "Super Administrador", "Administrador")


def puede_crear_o_desactivar_condominio(usuario):
    """Dar de alta un condominio o sacarlo de servicio es decisión de la plataforma, no de cada administración."""
    return es_super_administrador(usuario)


def puede_gestionar_areas(usuario):
    return tiene_rol(usuario, "Administrador", "Gestor")


def puede_gestionar_roles(usuario):
    return es_super_administrador(usuario)


def lista_roles():
    # Los roles ahora son opciones de texto del modelo; se entregan con .id y .nombre
    # para que las plantillas que recorren "roles" sigan funcionando.
    return [SimpleNamespace(id=valor, nombre=valor) for valor in Usuario.Rol.values]


def resolver_username(identificador):
    """
    Permite iniciar sesión con el nombre de usuario o con el RUT.
    Un username exacto tiene prioridad; si no existe y el texto es un RUT válido,
    se busca el Usuario con ese RUT y se devuelve el username de su cuenta.
    """
    if User.objects.filter(username=identificador).exists():
        return identificador

    try:
        validar_rut(identificador)
    except ValidationError:
        return identificador

    perfil = Usuario.objects.select_related("user").filter(
        rut=formatear_rut(identificador),
        user__isnull=False
    ).first()

    return perfil.user.username if perfil else identificador


# ============================== AUTENTICACIÓN ==============================

def _cuenta_desactivada(username, password):
    """
    Si el usuario y la contraseña son correctos pero la cuenta está desactivada, devuelve
    (True, perfil). Django rechaza a los usuarios inactivos sin decir por qué; aquí se revisa
    aparte para poder avisarle. Solo se revela con la contraseña correcta, así nadie puede
    averiguar qué cuentas existen o están desactivadas.
    """
    user = User.objects.filter(username=username).first()
    if user is None or not user.check_password(password):
        return False, None
    perfil = Usuario.objects.select_related("condominio").filter(user=user).first()
    if user.is_active and (perfil is None or perfil.activo):
        return False, None
    return True, perfil


def _render_cuenta_desactivada(request, perfil):
    return render(request, "core/login.html", {"cuenta_desactivada": True})


def login_view(request):
    if request.user.is_authenticated:
        return redirect("inicio")

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")

        usuario_django = authenticate(
            request,
            username=resolver_username(username),
            password=password
        )

        if usuario_django is not None:
            try:
                usuario = Usuario.objects.select_related(
                    "condominio"
                ).get(user=usuario_django)

            except Usuario.DoesNotExist:
                return render(request, "core/login.html", {
                    "error": "La cuenta no está configurada correctamente."
                })

            if not usuario.activo:
                return _render_cuenta_desactivada(request, usuario)

            login(request, usuario_django)
            HistorialAdministrativo.objects.create(
                actor=usuario,
                condominio=usuario.condominio,
                accion=HistorialAdministrativo.Accion.INICIO_SESION,
                modelo="Acceso",
                objeto_id=str(usuario.pk),
                objeto="Inicio de sesión",
                campos=[],
            )
            return redirect("inicio")

        desactivada, perfil = _cuenta_desactivada(resolver_username(username), password)
        if desactivada:
            return _render_cuenta_desactivada(request, perfil)

        return render(request, "core/login.html", {
            "error": "Usuario o contraseña incorrectos."
        })

    return render(request, "core/login.html")


@login_required
def logout_view(request):
    logout(request)
    return redirect("landing")


# ============================== HU-010: RECUPERAR CONTRASEÑA ==============================

def password_reset_request(request):
    for usuario in Usuario.objects.select_related("user").filter(
        user__isnull=False
    ):
        if usuario.user.email != usuario.email:
            usuario.user.email = usuario.email
            usuario.user.save(update_fields=["email"])

    # El enlace del correo usa la IP de la red (o SITIO_URL), no localhost: ver core/enlaces.py
    protocolo, dominio = base_publica(request)
    vista = PasswordResetView.as_view(
        template_name="core/password_reset.html",
        email_template_name="core/password_reset_email.html",
        subject_template_name="core/password_reset_subject.txt",
        success_url=reverse_lazy("password_reset_done"),
        extra_email_context={"domain": dominio, "protocol": protocolo},
    )

    return vista(request)


def password_reset_done(request):
    vista = PasswordResetDoneView.as_view(
        template_name="core/password_reset_done.html"
    )

    return vista(request)


def password_reset_confirm(request, uidb64, token):
    vista = PasswordResetConfirmView.as_view(
        template_name="core/password_reset_confirm.html",
        success_url=reverse_lazy("password_reset_complete")
    )

    return vista(
        request,
        uidb64=uidb64,
        token=token
    )


def password_reset_complete(request):
    vista = PasswordResetCompleteView.as_view(
        template_name="core/password_reset_complete.html"
    )

    return vista(request)


# ============================== DASHBOARD ==============================

@login_required
def inicio(request):
    usuario = obtener_usuario(request)
    condominios = usuario.condominios_asignados().filter(activo=True).order_by("nombre")
    reservas = Reservacion.objects.none()
    tickets = Ticket.objects.none()
    if usuario.rol == Usuario.Rol.RESIDENTE:
        reservas = Reservacion.objects.filter(
            usuario=usuario,
            estado__in=(Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO),
            fecha_reserva__gte=timezone.now(),
        )
        tickets = Ticket.objects.filter(
            usuario=usuario,
            estado__in=Ticket.ABIERTOS,
        )
    elif usuario.rol in (Usuario.Rol.SUPER, Usuario.Rol.ADMINISTRADOR, Usuario.Rol.GESTOR):
        reservas = Reservacion.objects.filter(
            unidad__edificio__condominio__in=condominios,
            estado__in=(Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO),
            fecha_reserva__gte=timezone.now(),
        )
        tickets = Ticket.objects.filter(
            condominio__in=condominios,
            estado__in=Ticket.ABIERTOS,
        )

    contexto = {
        "usuario": usuario,
        "reservas_proximas": reservas.count(),
        "tickets_pendientes": tickets.count(),
    }
    if usuario.rol == Usuario.Rol.SUPER:
        ahora = timezone.now()
        desde_30_dias = ahora - timedelta(days=30)
        condominios_activos = Condominio.objects.filter(activo=True)
        administradores_activos = Usuario.objects.filter(
            rol=Usuario.Rol.ADMINISTRADOR,
            activo=True,
        )
        condominios_con_admin = set(
            administradores_activos.filter(condominio__activo=True)
            .values_list("condominio_id", flat=True)
        )
        condominios_con_admin.update(
            administradores_activos.filter(condominios_administrados__activo=True)
            .values_list("condominios_administrados__pk", flat=True)
        )
        condominios_con_edificios = set(
            Edificio.objects.filter(condominio__activo=True, activo=True)
            .values_list("condominio_id", flat=True)
            .distinct()
        )
        sin_administrador = condominios_activos.exclude(pk__in=condominios_con_admin)
        sin_edificios = condominios_activos.exclude(pk__in=condominios_con_edificios)
        edificios_sin_configurar = Edificio.objects.filter(
            condominio__activo=True,
            activo=True,
        ).filter(Q(numero_pisos__isnull=True) | Q(viviendas_por_piso__isnull=True))
        usuarios_sin_condominio = Usuario.objects.filter(
            activo=True,
            rol__in=(Usuario.Rol.ADMINISTRADOR, Usuario.Rol.GESTOR),
            condominio__isnull=True,
            condominios_administrados__isnull=True,
        ).distinct()

        condominios_con_uso = list(condominios_activos.select_related("ciudad").annotate(
            tickets_30_dias=Count("tickets", filter=Q(tickets__creado__gte=desde_30_dias, tickets__creado__lte=ahora), distinct=True),
            anuncios_30_dias=Count("anuncios_oficiales", filter=Q(anuncios_oficiales__creado__gte=desde_30_dias, anuncios_oficiales__creado__lte=ahora), distinct=True),
            visitas_30_dias=Count("visitas", filter=Q(visitas__fecha_visita__gte=desde_30_dias.date(), visitas__fecha_visita__lte=timezone.localdate()), distinct=True),
        ).order_by("nombre", "pk"))
        for condominio in condominios_con_uso:
            condominio.actividad_30_dias = (
                condominio.tickets_30_dias
                + condominio.anuncios_30_dias
                + condominio.visitas_30_dias
            )
        condominios_con_uso.sort(key=lambda item: (-item.actividad_30_dias, item.nombre.casefold()))

        alertas_superadmin = []
        if sin_administrador.exists():
            alertas_superadmin.append({
                "titulo": "Condominios sin administrador activo",
                "cantidad": sin_administrador.count(),
                "detalle": "Revisa la asignación de administradores.",
                "url": reverse("administracion"),
            })
        if sin_edificios.exists():
            alertas_superadmin.append({
                "titulo": "Condominios sin edificios activos",
                "cantidad": sin_edificios.count(),
                "detalle": "No tienen edificios disponibles para operar.",
                "url": reverse("condominios_lista") + "?estado=activos",
            })
        if edificios_sin_configurar.exists():
            alertas_superadmin.append({
                "titulo": "Edificios por configurar",
                "cantidad": edificios_sin_configurar.count(),
                "detalle": "Falta indicar pisos o unidades por piso.",
                "url": reverse("condominios_lista") + "?estado=activos",
            })
        if usuarios_sin_condominio.exists():
            alertas_superadmin.append({
                "titulo": "Cuentas de gestión sin condominio",
                "cantidad": usuarios_sin_condominio.count(),
                "detalle": "Administradores o gestores sin comunidad asignada.",
                "url": reverse("usuarios_lista") + "?estado=activos",
            })

        contexto["es_dashboard_superadmin"] = True
        contexto["resumen_superadmin"] = {
            "condominios_activos": condominios_activos.count(),
            "condominios_inactivos": Condominio.objects.filter(activo=False).count(),
            "usuarios_activos": Usuario.objects.filter(activo=True).count(),
            "usuarios_inactivos": Usuario.objects.filter(activo=False).count(),
            "administradores_activos": administradores_activos.count(),
            "edificios_activos": Edificio.objects.filter(condominio__activo=True, activo=True).count(),
            "unidades_activas": Unidad.objects.filter(edificio__condominio__activo=True, edificio__activo=True, activo=True).count(),
            "invitaciones_pendientes": Invitacion.vigentes().filter(condominio__activo=True).count(),
            "desde_30_dias": desde_30_dias,
        }
        contexto["alertas_superadmin"] = alertas_superadmin
        contexto["actividad_superadmin"] = HistorialAdministrativo.objects.select_related(
            "actor", "condominio"
        ).filter(agrupado_en__isnull=True).order_by("-creado", "-pk")[:8]
        contexto["condominios_uso_superadmin"] = condominios_con_uso[:8]
    if usuario.rol == Usuario.Rol.RESIDENTE:
        unidades_residente = Unidad.objects.filter(
            Q(dueno=usuario) | Q(arrendatario=usuario), activo=True
        ).select_related("edificio", "edificio__condominio").distinct().order_by(
            "edificio__condominio__nombre", "edificio__numero", "piso", "posicion"
        )
        unidades_residente = list(unidades_residente)
        ids_unidades_residente = [unidad.pk for unidad in unidades_residente]
        ids_condominios_residente = {unidad.edificio.condominio_id for unidad in unidades_residente}
        condominios_residente = Condominio.objects.filter(
            pk__in=ids_condominios_residente, activo=True
        ).order_by("nombre")
        edificios_residente = Edificio.objects.filter(unidades__in=unidades_residente).values("pk")
        periodos_recientes = list(Periodo.objects.filter(
            condominio__in=condominios_residente,
            estado=Periodo.Estado.PUBLICADO,
        ).select_related("condominio").order_by("condominio_id", "-anio", "-mes"))
        ultimo_periodo_por_condominio = {}
        for periodo in periodos_recientes:
            ultimo_periodo_por_condominio.setdefault(periodo.condominio_id, periodo)
        periodos_vigentes = list(ultimo_periodo_por_condominio.values())
        liquidaciones_recientes = list(Liquidacion.objects.filter(
            periodo__in=periodos_vigentes,
            unidad_id__in=ids_unidades_residente,
        ).select_related("periodo", "periodo__condominio", "unidad", "unidad__edificio").annotate(
            total_pagado=Sum("pagos__monto")
        ).order_by(
            "periodo__condominio__nombre", "unidad__edificio__numero", "unidad__piso", "unidad__posicion"
        ))
        total_ultimo_cobro = sum((liquidacion.total for liquidacion in liquidaciones_recientes), Decimal("0"))
        total_pagado_ultimo_cobro = sum(
            (liquidacion.total_pagado or Decimal("0") for liquidacion in liquidaciones_recientes), Decimal("0")
        )
        porcentaje_ultimo_cobro = min(
            round(float(total_pagado_ultimo_cobro) * 100 / float(total_ultimo_cobro)), 100
        ) if total_ultimo_cobro else 0
        saldo_acumulado = Decimal("0")
        unidades_por_condominio = {}
        for unidad in unidades_residente:
            unidades_por_condominio.setdefault(unidad.edificio.condominio_id, []).append(unidad.pk)
        for condominio_id, periodo in ultimo_periodo_por_condominio.items():
            saldos = saldos_acumulados(periodo.condominio, periodo)
            saldo_acumulado += sum(
                (max(saldos.get(unidad_id, Decimal("0")), Decimal("0"))
                 for unidad_id in unidades_por_condominio.get(condominio_id, [])),
                Decimal("0"),
            )
        reservas_residente = Reservacion.objects.filter(
            usuario=usuario,
            estado__in=(Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO),
            fecha_reserva__gte=timezone.now(),
        ).select_related("area_comun", "unidad", "unidad__edificio", "unidad__edificio__condominio").order_by("fecha_reserva")
        tickets_residente = Ticket.objects.filter(
            usuario=usuario,
            estado__in=Ticket.ABIERTOS,
        ).select_related("condominio", "unidad").order_by("-actualizado")
        reservas_residente_count = reservas_residente.count()
        tickets_residente_count = tickets_residente.count()
        contexto.update({
            "unidades_residente": unidades_residente,
            "unidades_residente_resumen": unidades_residente[:4],
            "unidades_residente_adicionales": max(len(unidades_residente) - 4, 0),
            "condominios_residente": condominios_residente,
            "saldo_acumulado_residente": saldo_acumulado,
            "ultimo_cobro_total_residente": total_ultimo_cobro,
            "ultimo_cobro_pagado_residente": total_pagado_ultimo_cobro,
            "ultimo_cobro_porcentaje_residente": porcentaje_ultimo_cobro,
            "periodos_residente": periodos_vigentes,
            "reservas_residente_recientes": reservas_residente[:3],
            "tickets_residente_recientes": tickets_residente[:3],
            "tickets_pendientes": tickets_residente_count,
            "reservas_proximas": reservas_residente_count,
            "notificaciones_recientes": Notification.objects.filter(
                recipient=request.user
            ).order_by("-created_at", "-pk")[:5],
            "anuncios_oficiales_recientes": AnuncioOficial.objects.filter(
                estado=AnuncioOficial.Estado.PUBLICADO,
                condominio__in=condominios_residente,
            ).filter(
                Q(alcance=AnuncioOficial.Alcance.TODOS)
                | Q(alcance=AnuncioOficial.Alcance.EDIFICIOS, edificios__pk__in=edificios_residente)
                | Q(alcance=AnuncioOficial.Alcance.UNIDADES, unidades__in=unidades_residente)
            ).select_related("condominio", "autor").distinct().order_by("-creado", "-pk")[:5],
            "anuncios_residentes_recientes": AnuncioResidente.objects.filter(
                estado=AnuncioResidente.Estado.PUBLICADO,
            ).filter(
                Q(alcance=AnuncioResidente.Alcance.CONDOMINIO, condominio__in=condominios_residente)
                | Q(alcance=AnuncioResidente.Alcance.EDIFICIO, unidad__edificio__pk__in=edificios_residente)
            ).select_related("condominio", "autor").distinct().order_by("-creado", "-pk")[:5],
        })

    condominios_operativos = condominios
    condominio_operativo_id = ""
    if usuario.rol == Usuario.Rol.ADMINISTRADOR:
        condominio_operativo_id = request.GET.get("condominio", "").strip()
        seleccionado = condominios.filter(pk=condominio_operativo_id).first() if condominio_operativo_id else None
        if seleccionado:
            condominios_operativos = condominios.filter(pk=seleccionado.pk)
        else:
            condominio_operativo_id = ""
    if usuario.rol in (Usuario.Rol.ADMINISTRADOR, Usuario.Rol.GESTOR):
        hoy = timezone.localdate()
        ahora = timezone.now()
        siete_dias = hoy + timedelta(days=7)
        visitas_hoy = Visita.objects.filter(
            condominio__in=condominios_operativos,
            fecha_visita=hoy,
            estado__in=(Visita.Estado.PENDIENTE, Visita.Estado.PRESENTE),
        ).count()
        tickets_sin_movimiento_qs = Ticket.objects.filter(
            condominio__in=condominios_operativos,
            estado__in=Ticket.ABIERTOS,
            actualizado__lte=ahora - timedelta(days=7),
        ).select_related("unidad", "unidad__edificio", "condominio").order_by("actualizado")
        tickets_sin_movimiento = tickets_sin_movimiento_qs.count()
        registro_reciente = RegistroMantenimiento.objects.filter(
            elemento_id=OuterRef("pk")
        ).order_by("-fecha", "-pk")
        elementos_con_fecha = ElementoMantenimiento.objects.filter(
            condominio__in=condominios_operativos,
        ).annotate(
            fecha_proxima=Subquery(registro_reciente.values("proximo_mantenimiento")[:1])
        )
        mantenciones_vencidas = elementos_con_fecha.filter(fecha_proxima__lt=hoy).count()
        mantenciones_proximas = elementos_con_fecha.filter(
            fecha_proxima__gte=hoy, fecha_proxima__lte=siete_dias
        ).count()
        reservas_semana_qs = Reservacion.objects.filter(
            unidad__edificio__condominio__in=condominios_operativos,
            estado__in=(Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO),
            fecha_reserva__date__gte=hoy,
            fecha_reserva__date__lte=siete_dias,
        ).select_related("area_comun", "unidad", "unidad__edificio", "unidad__edificio__condominio").order_by("fecha_reserva")
        reservas_semana = reservas_semana_qs.count()
        sufijo_condominio = f"&condominio={condominio_operativo_id}" if condominio_operativo_id else ""
        tareas_operativas = [
            {
                "titulo": "Visitas hoy",
                "icono": "visitas",
                "cantidad": visitas_hoy,
                "detalle": "Registrar llegadas y salidas.",
                "url": f"{reverse('visitas:lista')}?todas=1&fecha={hoy.isoformat()}{sufijo_condominio}",
                "alerta": bool(visitas_hoy),
            },
            {
                "titulo": "Tickets sin actualización",
                "icono": "tickets",
                "cantidad": tickets_sin_movimiento,
                "detalle": "Abiertos hace 7 días o más.",
                "url": f"{reverse('tickets:lista')}?estado=abiertos&seguimiento=sin_movimiento{sufijo_condominio}",
                "alerta": bool(tickets_sin_movimiento),
            },
            {
                "titulo": "Mantenciones vencidas",
                "icono": "mantencion",
                "cantidad": mantenciones_vencidas,
                "detalle": "Revisar equipos con fecha vencida.",
                "url": f"{reverse('mantenimientos:lista')}?alerta=vencidos{sufijo_condominio}",
                "alerta": bool(mantenciones_vencidas),
            },
            {
                "titulo": "Mantenciones próximas",
                "icono": "herramientas",
                "cantidad": mantenciones_proximas,
                "detalle": "Programar servicios próximos.",
                "url": f"{reverse('mantenimientos:lista')}?alerta=proximos{sufijo_condominio}",
                "alerta": bool(mantenciones_proximas),
            },
            {
                "titulo": "Reservas esta semana",
                "icono": "reservas",
                "cantidad": reservas_semana,
                "detalle": "Agenda de la próxima semana.",
                "url": f"{reverse('reservaciones_lista')}?filtro=proximas&desde={hoy.isoformat()}&hasta={siete_dias.isoformat()}{sufijo_condominio}",
                "alerta": False,
            },
        ]
        contexto["tareas_operativas"] = tareas_operativas
        if usuario.rol == Usuario.Rol.GESTOR:
            contexto["resumen_gestor"] = {
                "visitas_hoy": visitas_hoy,
                "tickets_abiertos": tickets.count(),
                "tickets_sin_movimiento": tickets_sin_movimiento,
                "mantenciones_vencidas": mantenciones_vencidas,
                "mantenciones_proximas": mantenciones_proximas,
                "reservas_semana": reservas_semana,
                "condominios": condominios_operativos,
                "fecha_hoy": hoy,
            }
            contexto["tickets_gestor_recientes"] = Ticket.objects.filter(
                condominio__in=condominios_operativos,
            ).select_related("condominio", "unidad").order_by("-actualizado", "-pk")[:4]
            contexto["mantenciones_gestor_recientes"] = RegistroMantenimiento.objects.filter(
                elemento__condominio__in=condominios_operativos,
            ).select_related("elemento", "elemento__condominio").order_by("-fecha", "-pk")[:4]
            contexto["anuncios_gestor_recientes"] = AnuncioOficial.objects.filter(
                condominio__in=condominios_operativos,
                estado=AnuncioOficial.Estado.PUBLICADO,
            ).select_related("condominio", "autor").order_by("-creado", "-pk")[:4]

    # El superadministrador gestiona cuentas y condominios, pero no la operación diaria.
    # El dashboard de gestión corresponde al administrador de un condominio.
    if usuario.rol == Usuario.Rol.ADMINISTRADOR:
        condominio_id = condominio_operativo_id
        condominio_seleccionado = condominios.filter(pk=condominio_id).first() if condominio_id else None
        condominios_vista = (
            condominios.filter(pk=condominio_seleccionado.pk)
            if condominio_seleccionado
            else condominios
        )
        ahora = timezone.now()
        estados_reserva = (Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO)
        paneles = []
        for condominio in condominios_vista:
            periodo = Periodo.objects.filter(
                condominio=condominio,
                estado=Periodo.Estado.PUBLICADO,
            ).order_by("-anio", "-mes").first()
            total_liquidado = 0
            total_pagado = 0
            porcentaje_pagado = 0
            morosidad_monto = 0
            morosidad_unidades = 0
            liquidaciones_periodo = Liquidacion.objects.none()
            if periodo:
                liquidaciones_periodo = Liquidacion.objects.filter(periodo=periodo)
                total_liquidado = liquidaciones_periodo.aggregate(total=Sum("total"))["total"] or 0
                total_pagado = PagoRegistrado.objects.filter(
                    liquidacion__in=liquidaciones_periodo
                ).aggregate(total=Sum("monto"))["total"] or 0
                if total_liquidado:
                    porcentaje_pagado = min(round(float(total_pagado) * 100 / float(total_liquidado)), 100)
                saldos = saldos_acumulados(condominio, periodo)
                mora_unidades = resumen_mora(condominio)
                for liquidacion in liquidaciones_periodo.only("unidad_id", "saldo_anterior"):
                    saldo_unidad = saldos.get(liquidacion.unidad_id, 0)
                    mora = mora_unidades.get(liquidacion.unidad_id, {})
                    if esta_en_mora(saldo_unidad, mora):
                        # Morosidad: capital vencido más el interés de mora aún no cobrado
                        morosidad_monto += mora.get("principal_vencido", Decimal("0")) + mora.get("interes_por_facturar", Decimal("0"))
                        morosidad_unidades += 1

            reservas_condominio = Reservacion.objects.filter(
                unidad__edificio__condominio=condominio,
                estado__in=estados_reserva,
                fecha_reserva__gte=ahora,
            ).select_related("area_comun", "unidad", "unidad__edificio", "usuario").order_by("fecha_reserva")
            tickets_condominio = Ticket.objects.filter(
                condominio=condominio,
                estado__in=Ticket.ABIERTOS,
            ).select_related("unidad", "usuario", "asignado").order_by("-actualizado")
            tickets_por_estado = Ticket.objects.filter(condominio=condominio)
            paneles.append({
                "condominio": condominio,
                "periodo": periodo,
                "total_liquidado": total_liquidado,
                "total_pagado": total_pagado,
                "total_pendiente": max(total_liquidado - total_pagado, 0),
                "porcentaje_pagado": porcentaje_pagado,
                "morosidad_monto": morosidad_monto,
                "morosidad_unidades": morosidad_unidades,
                "reservas_pendientes": reservas_condominio.filter(estado=Reservacion.Estado.PENDIENTE).count(),
                "reservas_proximas": reservas_condominio.count(),
                "tickets_pendientes": tickets_condominio.count(),
                "tickets_abiertos": tickets_por_estado.filter(estado=Ticket.Estado.ABIERTO).count(),
                "tickets_en_atencion": tickets_por_estado.filter(estado__in=(Ticket.Estado.EN_REVISION, Ticket.Estado.ESPERANDO)).count(),
                "tickets_resueltos": tickets_por_estado.filter(estado__in=(Ticket.Estado.RESUELTO, Ticket.Estado.CERRADO)).count(),
            })

        contexto.update({
            "es_dashboard_administrador": True,
            "condominios": condominios,
            "condominio_filtro": str(condominio_seleccionado.pk) if condominio_seleccionado else "",
            "paneles_condominio": paneles,
            "notificaciones_recientes": Notification.objects.filter(
                recipient=request.user
            ).order_by("-created_at", "-pk")[:5],
            "anuncios_oficiales_recientes": AnuncioOficial.objects.filter(
                condominio__in=condominios_vista,
                estado=AnuncioOficial.Estado.PUBLICADO,
            ).select_related("condominio", "autor").order_by("-creado", "-pk")[:5],
            "anuncios_residentes_recientes": AnuncioResidente.objects.filter(
                condominio__in=condominios_vista,
                estado=AnuncioResidente.Estado.PUBLICADO,
            ).select_related("condominio", "autor").order_by("-creado", "-pk")[:5],
        })
        if not condominio_seleccionado:
            # "Todos" resume la actividad de cada condominio asignado.
            # Para pagos, suma el período publicado más reciente de cada uno.
            total_liquidado_todos = sum((panel["total_liquidado"] for panel in paneles), 0)
            total_pagado_todos = sum((panel["total_pagado"] for panel in paneles), 0)
            morosidad_todos = sum((panel["morosidad_monto"] for panel in paneles), 0)
            unidades_morosas_todas = sum((panel["morosidad_unidades"] for panel in paneles), 0)
            porcentaje_todos = (
                min(round(float(total_pagado_todos) * 100 / float(total_liquidado_todos)), 100)
                if total_liquidado_todos else 0
            )
            reservas_todas = Reservacion.objects.filter(
                unidad__edificio__condominio__in=condominios,
                estado__in=estados_reserva,
                fecha_reserva__gte=ahora,
            ).select_related(
                "area_comun", "unidad", "unidad__edificio", "unidad__edificio__condominio"
            ).order_by("fecha_reserva")
            tickets_todos = Ticket.objects.filter(
                condominio__in=condominios,
                estado__in=Ticket.ABIERTOS,
            ).select_related(
                "condominio", "unidad", "usuario", "asignado"
            ).order_by("-actualizado")
            contexto["resumen_todos"] = {
                "total_liquidado": total_liquidado_todos,
                "total_pagado": total_pagado_todos,
                "total_pendiente": max(total_liquidado_todos - total_pagado_todos, 0),
                "porcentaje_pagado": porcentaje_todos,
                "morosidad_monto": morosidad_todos,
                "morosidad_unidades": unidades_morosas_todas,
                "periodos_con_datos": sum(1 for panel in paneles if panel["periodo"]),
                "cantidad_condominios": len(paneles),
                "reservas_proximas": reservas_todas.count(),
                "reservas_pendientes": reservas_todas.filter(estado=Reservacion.Estado.PENDIENTE).count(),
                "tickets_pendientes": tickets_todos.count(),
                "tickets_abiertos": Ticket.objects.filter(condominio__in=condominios, estado=Ticket.Estado.ABIERTO).count(),
                "tickets_en_atencion": Ticket.objects.filter(condominio__in=condominios, estado__in=(Ticket.Estado.EN_REVISION, Ticket.Estado.ESPERANDO)).count(),
                "tickets_resueltos": Ticket.objects.filter(condominio__in=condominios, estado__in=(Ticket.Estado.RESUELTO, Ticket.Estado.CERRADO)).count(),
            }

    return render(request, "core/inicio.html", contexto)


# ============================== ADMINISTRACIÓN ==============================

@login_required
def administracion(request):
    usuario = obtener_usuario(request)

    if not es_super_administrador(usuario):
        return HttpResponseForbidden("Solo el Súper administrador puede acceder a esta sección.")

    administradores = Usuario.objects.filter(
        rol=Usuario.Rol.ADMINISTRADOR,
    ).prefetch_related("condominios_administrados", "condominio").order_by("apellido", "nombre")
    return render(request, "core/superadmin_administradores.html", {
        "usuario": usuario,
        "administradores": administradores,
    })


@login_required
def superadmin_administrador_detalle(request, usuario_id):
    superadmin = obtener_usuario(request)
    if not es_super_administrador(superadmin):
        return redirect("inicio")

    administrador = get_object_or_404(
        Usuario.objects.select_related("user").filter(
            pk=usuario_id,
            rol=Usuario.Rol.ADMINISTRADOR,
        )
    )
    unidades_detalle = Unidad.objects.select_related(
        "dueno", "arrendatario"
    ).order_by("piso", "posicion")
    edificios_detalle = Edificio.objects.order_by("-activo", "numero").prefetch_related(
        Prefetch("unidades", queryset=unidades_detalle, to_attr="unidades_detalle")
    )
    areas_detalle = AreaComun.objects.select_related("costo").prefetch_related("horarios")
    condominios = list(
        administrador.condominios_asignados().select_related("ciudad").prefetch_related(
            Prefetch("edificios_set", queryset=edificios_detalle, to_attr="edificios_detalle"),
            Prefetch("areas_comunes", queryset=areas_detalle, to_attr="areas_detalle"),
            "administradores_asignados",
        ).order_by("nombre")
    )
    dias_semana = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
    for condominio in condominios:
        condominio.unidades_activas_total = 0
        condominio.unidades_inactivas_total = 0
        condominio.administradores_detalle = list(condominio.administradores_asignados.all())
        if administrador.condominio_id == condominio.pk and all(
            item.pk != administrador.pk for item in condominio.administradores_detalle
        ):
            condominio.administradores_detalle.append(administrador)
        for area in condominio.areas_detalle:
            area.horarios_detalle = [
                {
                    "dia": dias_semana[horario.dia_semana],
                    "inicio": horario.hora_inicio,
                    "fin": horario.hora_fin,
                }
                for horario in area.horarios.all()
                if 0 <= horario.dia_semana < len(dias_semana)
            ]
        for edificio in condominio.edificios_detalle:
            for unidad in edificio.unidades_detalle:
                unidad.tiene_alicuota = unidad.alicuota is not None
            edificio.unidades_activas = [u for u in edificio.unidades_detalle if u.activo]
            edificio.unidades_inactivas = [u for u in edificio.unidades_detalle if not u.activo]
            condominio.unidades_activas_total += len(edificio.unidades_activas)
            condominio.unidades_inactivas_total += len(edificio.unidades_inactivas)
        condominio.residentes_activos_total = Usuario.objects.filter(
            condominio=condominio,
            rol=Usuario.Rol.RESIDENTE,
            activo=True,
        ).count()

    return render(request, "core/superadmin_administrador_detalle.html", {
        "usuario": superadmin,
        "administrador": administrador,
        "condominios": condominios,
    })


@login_required
def historial_administrativo(request):
    actor = obtener_usuario(request)
    if actor.rol not in (Usuario.Rol.SUPER, Usuario.Rol.ADMINISTRADOR, Usuario.Rol.GESTOR):
        return redirect("inicio")

    condominios = actor.condominios_asignados().filter(activo=True).order_by("nombre")
    historial = HistorialAdministrativo.objects.select_related("actor", "condominio").filter(
        agrupado_en__isnull=True
    )
    if actor.rol != Usuario.Rol.SUPER:
        historial = historial.filter(condominio__in=condominios)

    condominio_filtro = request.GET.get("condominio", "").strip()
    if condominio_filtro.isdigit() and condominios.filter(pk=condominio_filtro).exists():
        historial = historial.filter(condominio_id=condominio_filtro)
    else:
        condominio_filtro = ""
    accion_filtro = request.GET.get("accion", "").strip()
    if accion_filtro in HistorialAdministrativo.Accion.values:
        historial = historial.filter(accion=accion_filtro)
    else:
        accion_filtro = ""
    desde = request.GET.get("desde", "").strip()
    hasta = request.GET.get("hasta", "").strip()
    try:
        if desde:
            historial = historial.filter(creado__date__gte=date.fromisoformat(desde))
    except ValueError:
        desde = ""
    try:
        if hasta:
            historial = historial.filter(creado__date__lte=date.fromisoformat(hasta))
    except ValueError:
        hasta = ""
    busqueda = request.GET.get("q", "").strip()
    if busqueda:
        for termino in busqueda.split():
            historial = historial.filter(
                Q(modelo__icontains=termino)
                | Q(objeto__icontains=termino)
                | Q(objeto_id__icontains=termino)
                | Q(actor__nombre__icontains=termino)
                | Q(actor__apellido__icontains=termino)
                | Q(actor__nombre2__icontains=termino)
                | Q(actor__apellido2__icontains=termino)
                | Q(actor__rut__icontains=termino)
            )
    paginacion = paginar(request, historial.order_by("-creado", "-pk"))
    etiquetas_campo = {"activo": "Estado", "is_active": "Estado", "password": "Contraseña"}
    for evento in paginacion["page_obj"].object_list:
        for cambio in evento.campos:
            if not isinstance(cambio, dict):
                continue
            campo = cambio.get("campo", "")
            cambio["campo"] = etiquetas_campo.get(campo.lower(), campo.replace("_", " ").capitalize())
            for clave in ("antes", "despues"):
                valor = cambio.get(clave)
                if valor == "True":
                    cambio[clave] = "Sí"
                elif valor == "False":
                    cambio[clave] = "No"
                elif valor in (None, "None", ""):
                    cambio[clave] = "Sin asignar"
                elif isinstance(valor, str):
                    fecha_hora = parse_datetime(valor)
                    if fecha_hora:
                        if timezone.is_aware(fecha_hora):
                            fecha_hora = timezone.localtime(fecha_hora)
                        cambio[clave] = fecha_hora.strftime("%d/%m/%Y %H:%M")
    return render(request, "core/historial_administrativo.html", {
        "usuario_actual": actor,
        "historial": paginacion["page_obj"],
        "condominios": condominios,
        "condominio_filtro": condominio_filtro,
        "accion_filtro": accion_filtro,
        "acciones": HistorialAdministrativo.Accion.choices,
        "desde": desde,
        "hasta": hasta,
        "busqueda": busqueda,
        **paginacion,
    })


@login_required
def historial_alicuotas_detalle(request, historial_id):
    actor = obtener_usuario(request)
    if actor.rol not in (Usuario.Rol.SUPER, Usuario.Rol.ADMINISTRADOR, Usuario.Rol.GESTOR):
        return redirect("inicio")

    evento = get_object_or_404(
        HistorialAdministrativo.objects.select_related("actor", "condominio"),
        pk=historial_id,
        modelo="Alícuotas",
    )
    if actor.rol != Usuario.Rol.SUPER and not actor.puede_acceder_condominio(evento.condominio_id):
        return HttpResponseForbidden("No tienes acceso al historial de este condominio.")

    busqueda = request.GET.get("q", "").strip()[:100]
    detalles = evento.detalle_alicuotas.all()
    if busqueda:
        detalles = detalles.filter(Q(edificio__icontains=busqueda) | Q(unidad__icontains=busqueda))
    paginacion = paginar(request, detalles, por_pagina=50)
    for detalle in paginacion["page_obj"].object_list:
        detalle.tiene_alicuota_anterior = detalle.alicuota_anterior is not None
    return render(request, "core/historial_alicuotas_detalle.html", {
        "evento": evento,
        "detalles": paginacion["page_obj"],
        "busqueda": busqueda,
        **paginacion,
    })


# ============================== LISTA DE USUARIOS ==============================

@login_required
def usuarios_lista(request):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_usuarios(usuario_actual):
        return redirect("inicio")

    if es_super_administrador(usuario_actual):
        condominios = Condominio.objects.all()
        usuarios = Usuario.objects.all()
    else:
        condominios = usuario_actual.condominios_asignados()
        usuarios = Usuario.objects.select_related("user", "condominio").filter(
            Q(condominio__in=condominios)
            | Q(condominios_administrados__in=condominios)
            | Q(unidades_propias__edificio__condominio__in=condominios)
            | Q(unidades_arrendadas__edificio__condominio__in=condominios)
        ).exclude(rol__in=(Usuario.Rol.ADMINISTRADOR, Usuario.Rol.SUPER)).distinct()

    busqueda = request.GET.get("q", "").strip()
    condominio_id = request.GET.get("condominio", "").strip()
    edificio_id = request.GET.get("edificio", "").strip()
    rol_filtro = request.GET.get("rol", "").strip()
    estado_filtro = request.GET.get("estado", "todos").strip()

    condominios = condominios.order_by("nombre", "pk")
    edificios = Edificio.objects.filter(condominio__in=condominios).select_related("condominio")
    condominio_seleccionado = condominios.filter(pk=condominio_id).first() if condominio_id.isdigit() else None
    edificios = edificios.filter(condominio=condominio_seleccionado) if condominio_seleccionado else edificios.none()

    if condominio_seleccionado:
        usuarios = usuarios.filter(
            Q(condominio=condominio_seleccionado)
            | Q(condominios_administrados=condominio_seleccionado)
            | Q(unidades_propias__edificio__condominio=condominio_seleccionado)
            | Q(unidades_arrendadas__edificio__condominio=condominio_seleccionado)
        )
    edificio_seleccionado = edificios.filter(pk=edificio_id).first() if edificio_id.isdigit() else None
    if edificio_seleccionado:
        usuarios = usuarios.filter(
            Q(condominio_id=edificio_seleccionado.condominio_id)
            | Q(condominios_administrados=edificio_seleccionado.condominio_id)
            | Q(unidades_propias__edificio=edificio_seleccionado)
            | Q(unidades_arrendadas__edificio=edificio_seleccionado)
        )
    if rol_filtro in Usuario.Rol.values:
        usuarios = usuarios.filter(rol=rol_filtro)
    else:
        rol_filtro = ""
    if estado_filtro == "activos":
        usuarios = usuarios.filter(activo=True)
    elif estado_filtro == "inactivos":
        usuarios = usuarios.filter(activo=False)
    else:
        estado_filtro = "todos"

    if busqueda:
        for termino in busqueda.split():
            usuarios = usuarios.filter(
                Q(nombre__icontains=termino)
                | Q(apellido__icontains=termino)
                | Q(nombre2__icontains=termino)
                | Q(apellido2__icontains=termino)
                | Q(email__icontains=termino)
                | Q(user__username__icontains=termino)
                | Q(rut__icontains=termino)
                | Q(condominio__nombre__icontains=termino)
                | Q(condominios_administrados__nombre__icontains=termino)
                | Q(unidades_propias__numero_unidad__icontains=termino)
                | Q(unidades_propias__edificio__nombre__icontains=termino)
                | Q(unidades_arrendadas__numero_unidad__icontains=termino)
                | Q(unidades_arrendadas__edificio__nombre__icontains=termino)
            )

    usuarios = usuarios.select_related("user", "condominio").prefetch_related(
        "condominios_administrados",
        "unidades_propias__edificio__condominio",
        "unidades_arrendadas__edificio__condominio",
    ).distinct()
    paginacion = paginar(request, usuarios.order_by("apellido", "nombre", "pk"))
    for usuario_item in paginacion["page_obj"]:
        unidades_propias = list(usuario_item.unidades_propias.all())
        unidades_arrendadas = list(usuario_item.unidades_arrendadas.all())
        usuario_item.relaciones_unidad_mixtas = bool(unidades_propias and unidades_arrendadas)
        condominios_unidades = {
            unidad.edificio.condominio_id
            for unidad in unidades_propias + unidades_arrendadas
        }
        condominios_admin = {c.pk for c in usuario_item.condominios_administrados.all()}
        usuario_item.mostrar_condominio_directo = bool(
            usuario_item.condominio_id
            and usuario_item.condominio_id not in condominios_unidades
            and usuario_item.condominio_id not in condominios_admin
        )

        if usuario_item.rol == Usuario.Rol.RESIDENTE:
            es_dueno = bool(unidades_propias)
            es_arrendatario = bool(unidades_arrendadas)
            vive_como_dueno = any(unidad.propietario_vive for unidad in unidades_propias)
            if es_dueno and es_arrendatario:
                usuario_item.rol_en_listado = (
                    "Residente / dueño y arrendatario" if vive_como_dueno else "Dueño y arrendatario"
                )
            elif es_dueno:
                usuario_item.rol_en_listado = "Residente / dueño" if vive_como_dueno else "Dueño"
            elif es_arrendatario:
                usuario_item.rol_en_listado = "Arrendatario"
            else:
                usuario_item.rol_en_listado = "Residente"
        else:
            usuario_item.rol_en_listado = usuario_item.get_rol_display().capitalize()

    return render(request, "core/usuarios/lista.html", {
        "usuario": usuario_actual,
        "usuarios": paginacion["page_obj"],
        "busqueda": busqueda,
        "condominios_filtro": condominios,
        "edificios_filtro": edificios,
        "condominio_filtro": str(condominio_seleccionado.pk) if condominio_seleccionado else "",
        "edificio_filtro": str(edificio_seleccionado.pk) if edificio_seleccionado else "",
        "rol_filtro": rol_filtro,
        "estado_filtro": estado_filtro,
        "roles_filtro": Usuario.Rol.choices,
        **paginacion,
    })


@login_required
@require_GET
def personas_sugerencias(request):
    """Sugerencias breves para filtros de personas, limitadas al ámbito visible del usuario."""
    actor = obtener_usuario(request)
    if not actor.activo:
        return JsonResponse({"resultados": []}, status=403)

    consulta = request.GET.get("q", "").strip()
    if len(consulta) < 2:
        return JsonResponse({"resultados": []})

    condominios = actor.condominios_asignados()
    ambito = request.GET.get("ambito", "residentes")
    if ambito == "usuarios" and not puede_gestionar_usuarios(actor):
        return JsonResponse({"resultados": []}, status=403)
    if ambito == "auditoria" and actor.rol not in (
        Usuario.Rol.SUPER, Usuario.Rol.ADMINISTRADOR, Usuario.Rol.GESTOR,
    ):
        return JsonResponse({"resultados": []}, status=403)
    condominio_id = request.GET.get("condominio", "").strip()
    if condominio_id:
        if not condominio_id.isdigit() or not condominios.filter(pk=condominio_id).exists():
            return JsonResponse({"resultados": []})
        condominios = condominios.filter(pk=condominio_id)

    if actor.rol == Usuario.Rol.SUPER:
        personas = Usuario.objects.all()
    elif actor.rol == Usuario.Rol.RESIDENTE:
        personas = Usuario.objects.filter(pk=actor.pk)
    else:
        personas = Usuario.objects.filter(
            Q(condominio__in=condominios)
            | Q(condominios_administrados__in=condominios)
            | Q(unidades_propias__edificio__condominio__in=condominios)
            | Q(unidades_arrendadas__edificio__condominio__in=condominios)
        ).exclude(rol__in=(Usuario.Rol.ADMINISTRADOR, Usuario.Rol.SUPER)).distinct()

    if ambito == "residentes":
        personas = personas.filter(rol=Usuario.Rol.RESIDENTE)
    elif ambito == "tickets":
        from tickets.permisos import tickets_visibles

        tickets = tickets_visibles(actor)
        if condominio_id:
            tickets = tickets.filter(condominio_id=condominio_id)
        personas = Usuario.objects.filter(pk__in=tickets.values("usuario_id"))
    elif ambito == "auditoria":
        historial = HistorialAdministrativo.objects.all()
        if actor.rol != Usuario.Rol.SUPER:
            historial = historial.filter(condominio__in=condominios)
        elif condominio_id:
            historial = historial.filter(condominio_id=condominio_id)
        personas = Usuario.objects.filter(pk__in=historial.values("actor_id"))
    elif ambito != "usuarios":
        return JsonResponse({"resultados": []}, status=400)

    if actor.rol == Usuario.Rol.RESIDENTE:
        personas = personas.filter(pk=actor.pk)

    compacta = "".join(caracter for caracter in consulta if caracter.isalnum()).upper()
    coincidencia = Q()
    for termino in consulta.split():
        coincidencia &= (
            Q(nombre__icontains=termino)
            | Q(nombre2__icontains=termino)
            | Q(apellido__icontains=termino)
            | Q(apellido2__icontains=termino)
            | Q(rut__icontains=termino)
            | Q(email__icontains=termino)
        )
    if compacta:
        personas = personas.annotate(
            rut_compacto=Replace(Replace("rut", Value("-"), Value("")), Value("."), Value(""))
        )
        coincidencia |= Q(rut_compacto__icontains=compacta)

    resultados = []
    personas = personas.filter(coincidencia).order_by("apellido", "nombre", "pk").distinct()[:8]
    for persona in personas:
        nombre = " ".join(parte for parte in (
            persona.nombre, persona.nombre2, persona.apellido, persona.apellido2,
        ) if parte)
        resultados.append({
            "nombre": nombre,
            "rut": persona.rut or "",
            "rol": persona.get_rol_display() if hasattr(persona, "get_rol_display") else persona.rol,
        })
    return JsonResponse({"resultados": resultados})


# ============================== CREAR USUARIO ==============================

@login_required
def usuario_crear(request):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_usuarios(usuario_actual):
        return redirect("inicio")

    roles = lista_roles()
    ciudades_sugeridas = ciudades_chile() if es_super_administrador(usuario_actual) else []

    condominios = usuario_actual.condominios_asignados().filter(activo=True)

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        password_confirmacion = request.POST.get(
            "password_confirmacion",
            ""
        )
        nombre = request.POST.get("nombre", "").strip()
        nombre2 = request.POST.get("nombre2", "").strip()
        apellido = request.POST.get("apellido", "").strip()
        apellido2 = request.POST.get("apellido2", "").strip()
        email = request.POST.get("email", "").strip().lower()
        telefono = request.POST.get("telefono", "").strip()
        rut = request.POST.get("rut", "").strip()
        rol_id = request.POST.get("rol", "").strip()
        condominio_id = request.POST.get("condominio", "").strip()
        condominios_administrados_ids = request.POST.getlist("condominios_administrados")
        crear_condominio = (
            es_super_administrador(usuario_actual)
            and request.POST.get("crear_condominio") == "on"
        )
        nombre_condominio = request.POST.get("nombre_condominio", "").strip()
        direccion_condominio = request.POST.get("direccion_condominio", "").strip()
        ciudad_condominio = request.POST.get("ciudad_condominio", "").strip()
        edificios_condominio = request.POST.get("edificios_condominio", "1").strip()
        es_propietario = request.POST.get("es_propietario", "")

        errores = []

        if not username:
            errores.append(
                "Debes ingresar un nombre de usuario."
            )

        if not password:
            errores.append(
                "Debes ingresar una contraseña."
            )

        if password != password_confirmacion:
            errores.append(
                "Las contraseñas no coinciden."
            )

        if not nombre:
            errores.append(
                "Debes ingresar el nombre."
            )

        if not apellido:
            errores.append(
                "Debes ingresar el apellido."
            )

        if not email:
            errores.append(
                "Debes ingresar un correo electrónico."
            )

        if not rol_id:
            errores.append(
                "Debes seleccionar un rol."
            )

        rut_normalizado = None

        if not rut:
            errores.append(
                "Debes ingresar el RUT."
            )

        else:
            try:
                validar_rut(rut)

                rut_normalizado = formatear_rut(rut)

                if Usuario.objects.filter(
                    rut=rut_normalizado
                ).exists():
                    errores.append(
                        "El RUT ya está registrado."
                    )

            except ValidationError as error:
                errores.extend(error.messages)

        telefono_normalizado = ""

        if telefono:
            try:
                validar_telefono(telefono)
                telefono_normalizado = formatear_telefono(telefono)

            except ValidationError as error:
                errores.extend(error.messages)

        if username and User.objects.filter(
            username=username
        ).exists():
            errores.append(
                "El nombre de usuario ya está registrado."
            )

        if email:
            try:
                validar_email(email)

            except ValidationError as error:
                errores.extend(error.messages)

            if Usuario.objects.filter(
                email__iexact=email
            ).exists():
                errores.append(
                    "El correo electrónico ya está registrado."
                )

        rol = None

        if rol_id:
            if rol_id in Usuario.Rol.values:
                rol = rol_id

            else:
                errores.append(
                    "El rol seleccionado no es válido."
                )

        condominio = None

        if condominio_id:
            try:
                condominio = Condominio.objects.get(
                    id=int(condominio_id),
                    activo=True,
                )

            except (Condominio.DoesNotExist, ValueError):
                errores.append(
                    "El condominio seleccionado no es válido."
                )

        if es_administrador(usuario_actual) and rol == Usuario.Rol.SUPER:
            errores.append("Un Administrador no puede crear un Super Administrador.")

        if condominio and not usuario_actual.puede_acceder_condominio(condominio.id):
            errores.append("No tienes permiso para crear usuarios en ese condominio.")

        if rol == Usuario.Rol.ADMINISTRADOR:
            if crear_condominio:
                condominios_administrados_ids = []
            elif not condominios_administrados_ids and condominio:
                condominios_administrados_ids = [str(condominio.id)]
            if not crear_condominio:
                asignaciones = list(condominios.filter(pk__in=condominios_administrados_ids))
                if not asignaciones or len(asignaciones) != len(set(condominios_administrados_ids)):
                    errores.append("Selecciona uno o más condominios para el Administrador.")
                elif not condominio or condominio.id not in {item.id for item in asignaciones}:
                    condominio = asignaciones[0]

        if es_super_administrador(usuario_actual) and rol != Usuario.Rol.SUPER:
            if crear_condominio:
                if not nombre_condominio:
                    errores.append("Ingresa el nombre del nuevo condominio.")
                if not direccion_condominio:
                    errores.append("Ingresa la dirección del nuevo condominio.")
                if not ciudad_condominio:
                    errores.append("Indica la ciudad del nuevo condominio.")
                try:
                    edificios_condominio_numero = int(edificios_condominio)
                    if edificios_condominio_numero < 1:
                        raise ValueError
                except ValueError:
                    edificios_condominio_numero = 1
                    errores.append("El condominio debe tener al menos un edificio.")
            elif not condominio and rol != Usuario.Rol.ADMINISTRADOR:
                errores.append("Selecciona el condominio al que pertenece este usuario o crea uno nuevo.")
        elif crear_condominio:
            errores.append("Solo puedes asociar un condominio nuevo a una cuenta que pertenezca a un condominio.")

        unidad_residente = None
        if rol == Usuario.Rol.RESIDENTE:
            if crear_condominio:
                errores.append("Primero crea las unidades del condominio y luego registra al residente.")
            elif not condominio:
                errores.append("Selecciona el condominio del residente.")
            else:
                edificios_condominio = condominio.edificios_set.order_by("numero", "id")
                edificio_seleccionado = None
                if edificios_condominio.count() == 1:
                    edificio_seleccionado = edificios_condominio.first()
                else:
                    edificio_id = request.POST.get("edificio", "").strip()
                    try:
                        edificio_seleccionado = edificios_condominio.filter(pk=int(edificio_id)).first()
                    except (TypeError, ValueError):
                        edificio_seleccionado = None
                    if not edificio_seleccionado:
                        errores.append("Selecciona el edificio del residente.")

                if edificio_seleccionado:
                    if es_propietario not in ("si", "no"):
                        errores.append("Indica si el residente es propietario de la unidad.")
                    campo_relacion = "dueno__isnull" if es_propietario == "si" else "arrendatario__isnull"
                    unidades_disponibles = Unidad.objects.filter(edificio=edificio_seleccionado, **{campo_relacion: True}).order_by("numero_unidad")
                    unidad_id = request.POST.get("unidad", "").strip()
                    try:
                        unidad_residente = unidades_disponibles.filter(pk=int(unidad_id)).first()
                    except (TypeError, ValueError):
                        unidad_residente = None
                    if not unidad_residente:
                        if not unidades_disponibles.exists():
                            errores.append("El edificio no tiene unidades disponibles para asignar.")
                        else:
                            errores.append("Selecciona una unidad disponible para el residente.")

        if not errores:

            with transaction.atomic():

                if crear_condominio:
                    ciudad = Ciudad.objects.filter(
                        nombre__iexact=ciudad_condominio
                    ).first()
                    if not ciudad:
                        ciudad = Ciudad.objects.create(nombre=ciudad_condominio)
                    condominio = Condominio.objects.create(
                        nombre=nombre_condominio,
                        direccion=direccion_condominio,
                        ciudad=ciudad,
                        edificios=edificios_condominio_numero,
                        activo=True,
                    )

                user = User.objects.create_user(
                    username=username,
                    password=password,
                    email=email
                )

                nuevo_usuario = Usuario.objects.create(
                    user=user,
                    condominio=condominio,
                    nombre=nombre,
                    nombre2=nombre2,
                    apellido=apellido,
                    apellido2=apellido2,
                    rol=rol,
                    email=email,
                    telefono=telefono_normalizado,
                    rut=rut_normalizado,
                    activo=True,
                )

                if rol == Usuario.Rol.ADMINISTRADOR:
                    if crear_condominio:
                        asignaciones = [condominio]
                    else:
                        asignaciones = list(condominios.filter(pk__in=condominios_administrados_ids))
                        if not asignaciones:
                            asignaciones = [condominio]
                    nuevo_usuario.condominios_administrados.set(asignaciones)

                if rol == Usuario.Rol.RESIDENTE:
                    if es_propietario == "si":
                        unidad_residente.dueno = nuevo_usuario
                        unidad_residente.propietario_vive = True
                        unidad_residente.save(update_fields=["dueno", "propietario_vive"])
                    else:
                        unidad_residente.arrendatario = nuevo_usuario
                        unidad_residente.save(update_fields=["arrendatario"])

            return redirect("usuarios_lista")

        return render(request, "core/usuarios/crear.html", {
            "usuario": usuario_actual,
            "roles": roles,
            "condominios": condominios,
            "ciudades_sugeridas": ciudades_sugeridas,
            "errores": errores,
            "datos": request.POST,
            "condominios_seleccionados": request.POST.getlist("condominios_administrados"),
        })

    return render(request, "core/usuarios/crear.html", {
        "usuario": usuario_actual,
        "roles": roles,
        "condominios": condominios,
        "ciudades_sugeridas": ciudades_sugeridas,
        "condominios_seleccionados": [],
    })


@login_required
def usuario_unidades_disponibles(request):
    usuario_actual = obtener_usuario(request)
    if not puede_gestionar_usuarios(usuario_actual):
        return JsonResponse({"edificios": []}, status=403)

    try:
        condominio_id = int(request.GET.get("condominio", ""))
    except (TypeError, ValueError):
        return JsonResponse({"edificios": []})

    condominio = Condominio.objects.filter(pk=condominio_id, activo=True).first()
    if not condominio or not usuario_actual.puede_acceder_condominio(condominio.id):
        return JsonResponse({"edificios": []})

    es_propietario = request.GET.get("es_propietario", "")
    if es_propietario not in ("si", "no"):
        return JsonResponse({"edificios": []})
    campo_relacion = "dueno__isnull" if es_propietario == "si" else "arrendatario__isnull"
    edificios = []
    for edificio in condominio.edificios_set.order_by("numero", "id"):
        unidades = edificio.unidades.filter(**{campo_relacion: True}).order_by("numero_unidad")
        edificios.append({
            "id": edificio.id,
            "nombre": edificio.nombre,
            "unidades": [{"id": unidad.id, "numero": unidad.numero_unidad} for unidad in unidades],
        })
    return JsonResponse({"edificios": edificios})


# ============================== EDITAR USUARIO ==============================

@login_required
def usuario_editar(request, usuario_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_usuarios(usuario_actual):
        return redirect("inicio")

    usuario = get_object_or_404(
        Usuario.objects.select_related(
            "user",
            "condominio"
        ),
        id=usuario_id
    )

    if es_administrador(usuario_actual):
        if not usuario_actual.condominios_asignados().filter(
            pk__in=usuario.condominios_asignados().values("id")
        ).exists():
            return redirect("usuarios_lista")

        if es_super_administrador(usuario):
            return redirect("usuarios_lista")

    rol_super_reservado = usuario.rol == Usuario.Rol.SUPER
    roles = [rol for rol in lista_roles() if rol.id != Usuario.Rol.SUPER]

    condominios = usuario_actual.condominios_asignados().filter(activo=True)

    if request.method == "POST":
        nombre = request.POST.get("nombre", "").strip()
        nombre2 = request.POST.get("nombre2", "").strip()
        apellido = request.POST.get("apellido", "").strip()
        apellido2 = request.POST.get("apellido2", "").strip()
        email = request.POST.get("email", "").strip().lower()
        telefono = request.POST.get("telefono", "").strip()
        rut = request.POST.get("rut", "").strip()
        rol_id = request.POST.get("rol", "").strip()
        condominio_id = request.POST.get("condominio", "").strip()
        condominios_administrados_ids = request.POST.getlist("condominios_administrados")
        activo = request.POST.get("activo") == "on"

        errores = []

        if not nombre:
            errores.append(
                "Debes ingresar el nombre."
            )

        if not apellido:
            errores.append(
                "Debes ingresar el apellido."
            )

        if not email:
            errores.append(
                "Debes ingresar un correo."
            )

        rut_normalizado = None

        if not rut:
            errores.append(
                "Debes ingresar el RUT."
            )

        else:
            try:
                validar_rut(rut)

                rut_normalizado = formatear_rut(rut)

                if Usuario.objects.filter(
                    rut=rut_normalizado
                ).exclude(
                    id=usuario.id
                ).exists():
                    errores.append(
                        "El RUT ya está registrado."
                    )

            except ValidationError as error:
                errores.extend(error.messages)

        telefono_normalizado = ""

        if telefono:
            try:
                validar_telefono(telefono)
                telefono_normalizado = formatear_telefono(telefono)

            except ValidationError as error:
                errores.extend(error.messages)

        if email:

            try:
                validar_email(email)

            except ValidationError as error:
                errores.extend(error.messages)

            if Usuario.objects.filter(
                email__iexact=email
            ).exclude(
                id=usuario.id
            ).exists():
                errores.append(
                    "El correo electrónico ya está registrado."
                )

        rol = Usuario.Rol.SUPER if rol_super_reservado else None

        if rol_super_reservado:
            # El rol de súper administrador se mantiene reservado y no se cambia
            # desde la edición normal de usuarios.
            pass
        elif not rol_id:
            errores.append(
                "Debes seleccionar un rol."
            )

        elif rol_id == Usuario.Rol.SUPER:
            errores.append(
                "No se puede asignar el rol de Súper administrador desde la edición de usuarios."
            )

        elif rol_id in Usuario.Rol.values:
            rol = rol_id

        else:
            errores.append(
                "El rol seleccionado no es válido."
            )

        condominio = None
        asignaciones = []
        if rol == Usuario.Rol.ADMINISTRADOR:
            if not condominios_administrados_ids and condominio_id:
                condominios_administrados_ids = [condominio_id]
            asignaciones = list(condominios.filter(pk__in=condominios_administrados_ids))
            if not asignaciones or len(asignaciones) != len(set(condominios_administrados_ids)):
                errores.append("Selecciona uno o más condominios para el Administrador.")
            else:
                condominio = asignaciones[0]
        elif condominio_id:
            try:
                condominio = condominios.get(id=int(condominio_id))
            except (Condominio.DoesNotExist, ValueError):
                errores.append("El condominio seleccionado no es válido o no está asignado a tu cuenta.")

        if rol and rol != Usuario.Rol.SUPER and not condominio:
            errores.append("Selecciona un condominio para este usuario.")

        if es_administrador(usuario_actual):

            if rol == Usuario.Rol.SUPER:
                errores.append(
                    "Un Administrador no puede asignar el rol de Super Administrador."
                )

        if usuario.id == usuario_actual.id and not activo:
            errores.append(
                "No puedes desactivar tu propia cuenta."
            )

        if not errores:

            with transaction.atomic():

                usuario.nombre = nombre
                usuario.nombre2 = nombre2
                usuario.apellido = apellido
                usuario.apellido2 = apellido2
                usuario.email = email
                usuario.telefono = telefono_normalizado
                usuario.rut = rut_normalizado
                usuario.rol = rol
                usuario.condominio = condominio
                usuario.activo = activo

                usuario.save()

                if rol == Usuario.Rol.ADMINISTRADOR:
                    usuario.condominios_administrados.set(asignaciones)
                else:
                    usuario.condominios_administrados.clear()

                if usuario.user:
                    usuario.user.email = email
                    usuario.user.is_active = activo

                    usuario.user.save(
                        update_fields=[
                            "email",
                            "is_active"
                        ]
                    )

            return redirect("usuarios_lista")

        return render(request, "core/usuarios/editar.html", {
            "usuario_actual": usuario_actual,
            "usuario": usuario,
            "roles": roles,
            "rol_super_reservado": rol_super_reservado,
            "condominios": condominios,
            "errores": errores,
            "datos": request.POST,
            "condominios_seleccionados": condominios_administrados_ids,
            "condominios_asignados_usuario": list(usuario.condominios_administrados.values_list("id", flat=True)),
        })

    return render(request, "core/usuarios/editar.html", {
        "usuario_actual": usuario_actual,
        "usuario": usuario,
        "roles": roles,
        "rol_super_reservado": rol_super_reservado,
        "condominios": condominios,
        "condominios_asignados_usuario": list(usuario.condominios_administrados.values_list("id", flat=True)),
    })


# ============================== CAMBIAR ESTADO DE USUARIO ==============================

@login_required
def usuario_cambiar_estado(request, usuario_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_usuarios(usuario_actual):
        return redirect("inicio")

    usuario = get_object_or_404(
        Usuario.objects.select_related(
            "condominio",
            "user"
        ),
        id=usuario_id
    )

    if usuario.id == usuario_actual.id:
        return redirect("usuarios_lista")

    if es_administrador(usuario_actual):

        if not usuario_actual.condominios_asignados().filter(
            pk__in=usuario.condominios_asignados().values("id")
        ).exists():
            return redirect("usuarios_lista")

        if es_super_administrador(usuario):
            return redirect("usuarios_lista")

    usuario.activo = not usuario.activo
    usuario.save(update_fields=["activo"])

    if usuario.user:
        usuario.user.is_active = usuario.activo
        usuario.user.save(
            update_fields=["is_active"]
        )

    return redirect("usuarios_lista")


# ============================== CONDOMINIOS ==============================

def leer_estimado_personas(texto, errores):
    """Estimado de personas por departamento: opcional, entre 1 y 20. Es una referencia, no un límite."""
    texto = (texto or "").strip()
    if not texto:
        return None
    try:
        valor = int(texto)
    except ValueError:
        valor = 0
    if not 1 <= valor <= 20:
        errores.append("El estimado de personas por departamento debe estar entre 1 y 20.")
        return None
    return valor


@login_required
def condominios_lista(request):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_condominio(usuario_actual):
        return redirect("inicio")

    condominios = usuario_actual.condominios_asignados()
    estado = request.GET.get("estado", "activos")
    if estado == "activos":
        condominios = condominios.filter(activo=True)
    elif estado == "inactivos":
        condominios = condominios.filter(activo=False)
    else:
        estado = "todos"
    busqueda = request.GET.get("q", "").strip()
    if busqueda:
        condominios = condominios.filter(
            Q(nombre__icontains=busqueda)
            | Q(direccion__icontains=busqueda)
            | Q(ciudad__nombre__icontains=busqueda)
        )
    condominios = condominios.select_related("ciudad").annotate(
        total_edificios=Count("edificios_set", distinct=True),
        total_unidades=Count("edificios_set__unidades", distinct=True),
    ).order_by("nombre", "pk")
    paginacion = paginar(request, condominios)

    return render(request, "core/condominios/lista.html", {
        "usuario": usuario_actual,
        "usuario_actual": usuario_actual,
        "condominios": paginacion["page_obj"],
        "busqueda": busqueda,
        "estado_filtro": estado,
        **paginacion,
    })


# ============================== CREAR CONDOMINIO ==============================

@login_required
def condominio_crear(request):
    """Crea condominio, edificios y unidades con el mismo formulario y la misma lógica del launch."""
    from launch.forms import CondominioForm
    from .servicios import crear_condominio

    usuario_actual = obtener_usuario(request)

    if not puede_crear_o_desactivar_condominio(usuario_actual):
        messages.error(request, "Solo el Super Administrador puede crear condominios.")
        return redirect("condominios_lista")

    form = CondominioForm(request.POST or None, request.FILES or None)

    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            condominio = crear_condominio(form.cleaned_data)
        total = Unidad.objects.filter(edificio__condominio=condominio).count()
        estacionamientos = condominio.estacionamientos.count()
        messages.success(
            request,
            f"Se creó «{condominio.nombre}» con {condominio.edificios} edificio(s) y {total} unidades"
            + (f", además de {estacionamientos} estacionamientos en subterráneo." if estacionamientos else "."),
        )
        return redirect("edificios_lista", condominio_id=condominio.pk)

    return render(request, "core/condominios/crear.html", {
        "usuario_actual": usuario_actual,
        "form": form,
    })


# ============================== EDITAR CONDOMINIO ==============================

def _contexto_edificios_nuevos(condominio):
    """Valores sugeridos para los edificios que se agreguen: la configuración más común."""
    configuraciones = Counter(
        (e.numero_pisos, e.viviendas_por_piso)
        for e in condominio.edificios_set.all()
        if e.numero_pisos and e.viviendas_por_piso
    )
    pisos, viviendas = configuraciones.most_common(1)[0][0] if configuraciones else ("", "")
    ultimo = condominio.edificios_set.order_by("-numero").values_list("numero", flat=True).first() or 0
    return {
        "nuevos_pisos_sugeridos": pisos,
        "nuevas_viviendas_sugeridas": viviendas,
        "siguiente_edificio": ultimo + 1,
        "formato_corto": condominio.formato_numeracion in FORMATOS_CORTOS,
    }


def _plan_edificios_nuevos(datos, condominio, edificios_actuales, cantidad):
    """Valida la configuración de los edificios que se agregan. Devuelve (plan, errores)."""
    from launch.forms import CondominioForm, MAX_VIVIENDAS_POR_PISO

    try:
        pisos = int(datos.get("nuevos_pisos", ""))
        viviendas = int(datos.get("nuevas_viviendas", ""))
    except (TypeError, ValueError):
        return [], ["Indica cuántos pisos y viviendas por piso tendrán los edificios nuevos."]
    if not 2 <= pisos <= 20:
        return [], ["Los edificios nuevos deben tener entre 2 y 20 pisos."]
    if not 1 <= viviendas <= MAX_VIVIENDAS_POR_PISO:
        return [], [f"Los edificios nuevos deben tener entre 1 y {MAX_VIVIENDAS_POR_PISO} viviendas por piso."]
    siguiente = max((e.numero for e in edificios_actuales), default=0) + 1
    try:
        plan = CondominioForm.planificar(
            range(siguiente, siguiente + cantidad), pisos, viviendas,
            datos.get("distribucion"), condominio.formato_numeracion,
        )
    except ValidationError as error:
        return [], list(error.messages)
    if condominio.formato_numeracion in FORMATOS_CORTOS and any(
        p["viviendas_por_piso"] > MAX_VIVIENDAS_COMPACTO for p in plan
    ):
        return [], [
            f"Este condominio usa numeración corta, que admite hasta {MAX_VIVIENDAS_COMPACTO} viviendas por piso: "
            "con más, dos unidades podrían quedar con el mismo número."
        ]
    return plan, []


@login_required
def condominio_editar(request, condominio_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_condominio(usuario_actual):
        return redirect("inicio")

    condominio = get_object_or_404(
        Condominio,
        id=condominio_id
    )

    if es_administrador(usuario_actual):

        if not usuario_actual.puede_acceder_condominio(condominio.id):
            return redirect("condominios_lista")

    ciudades = Ciudad.objects.all()

    if request.method == "POST":
        nombre = request.POST.get("nombre", "").strip()
        direccion = request.POST.get("direccion", "").strip()
        ciudad_id = request.POST.get("ciudad", "").strip()
        edificios_texto = request.POST.get("edificios", "").strip()
        # Solo el Super Administrador cambia el estado; para el resto se mantiene el actual
        if puede_crear_o_desactivar_condominio(usuario_actual):
            activo = request.POST.get("activo") == "on"
        else:
            activo = condominio.activo
        portada = request.FILES.get("portada")
        if portada:
            try:
                validar_imagen(portada)
            except ValidationError as error:
                errores_portada = error.messages
                portada = None
            else:
                errores_portada = []
        else:
            errores_portada = []
        modalidad_mora = request.POST.get("modalidad_mora", Condominio.ModalidadMora.REGLAMENTO_TIPO)
        tasa_mora_texto = request.POST.get("tasa_mora_anual", "").strip().replace(",", ".")
        fundamento_tasa_mora = request.POST.get("fundamento_tasa_mora", "").strip()

        errores = list(errores_portada)
        estimado_personas = leer_estimado_personas(request.POST.get("estimado_personas_departamento"), errores)

        if modalidad_mora not in Condominio.ModalidadMora.values:
            errores.append("Selecciona una modalidad de mora válida.")
            modalidad_mora = Condominio.ModalidadMora.REGLAMENTO_TIPO
        tasa_mora_anual = None
        if modalidad_mora == Condominio.ModalidadMora.REGLAMENTO_PROPIO:
            try:
                tasa_mora_anual = Decimal(tasa_mora_texto)
                if tasa_mora_anual <= 0:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                errores.append("Ingresa la tasa anual establecida en el reglamento del condominio.")
            if not fundamento_tasa_mora:
                errores.append("Indica el artículo o referencia del reglamento que establece la tasa.")
            from gastos_comunes.models import TasaInteresCorriente
            tasa_cmf = TasaInteresCorriente.objects.filter(
                vigente_desde__lte=timezone.localdate(),
            ).filter(Q(vigente_hasta__isnull=True) | Q(vigente_hasta__gte=timezone.localdate())).order_by("-vigente_desde").first()
            if not tasa_cmf:
                errores.append("No hay una tasa corriente CMF vigente para verificar el límite legal.")
            elif tasa_mora_anual is not None and tasa_mora_anual > tasa_cmf.tasa_anual / Decimal("2"):
                errores.append(f"La tasa no puede superar el 50% de la tasa corriente CMF vigente ({tasa_cmf.tasa_anual / Decimal('2')}% anual).")
        else:
            fundamento_tasa_mora = ""

        if not nombre:
            errores.append(
                "Debes ingresar el nombre del condominio."
            )

        if not direccion:
            errores.append(
                "Debes ingresar la dirección."
            )

        ciudad = None

        if ciudad_id:

            try:
                ciudad = Ciudad.objects.get(
                    id=int(ciudad_id)
                )

            except (Ciudad.DoesNotExist, ValueError):
                errores.append(
                    "La ciudad seleccionada no es válida."
                )

        else:
            errores.append(
                "Debes seleccionar una ciudad."
            )

        try:
            cantidad_edificios = int(edificios_texto)
            if cantidad_edificios < 1:
                raise ValueError
        except (TypeError, ValueError):
            cantidad_edificios = condominio.edificios_set.count()
            errores.append("El condominio debe tener al menos un edificio.")

        edificios_actuales = list(condominio.edificios_set.order_by("-numero", "-id"))
        cantidad_actual = len(edificios_actuales)
        edificios_a_eliminar = edificios_actuales[:max(0, cantidad_actual - cantidad_edificios)]
        if any(edificio.unidades.exists() for edificio in edificios_a_eliminar):
            errores.append("No se puede reducir la cantidad porque los edificios que se quitarían tienen unidades. Reasigna o elimina primero esas unidades.")

        # Edificios nuevos: se crean ya configurados (pisos, viviendas, omitidas, subterráneo)
        plan_nuevos = []
        if cantidad_edificios > cantidad_actual:
            plan_nuevos, errores_nuevos = _plan_edificios_nuevos(
                request.POST, condominio, edificios_actuales, cantidad_edificios - cantidad_actual,
            )
            errores.extend(errores_nuevos)

        if not errores:
            with transaction.atomic():
                if cantidad_edificios < cantidad_actual:
                    for edificio in edificios_a_eliminar:
                        edificio.delete()
                elif cantidad_edificios > cantidad_actual:
                    nuevos = agregar_edificios(condominio, plan_nuevos)
                    unidades_nuevas = sum(e.unidades.count() for e in nuevos)
                    messages.success(
                        request,
                        f"Se agregaron {len(nuevos)} edificio(s) con {unidades_nuevas} unidades: "
                        + ", ".join(e.nombre for e in nuevos) + ".",
                    )

                condominio.nombre = nombre
                condominio.direccion = direccion
                condominio.ciudad = ciudad
                condominio.edificios = cantidad_edificios
                condominio.activo = activo
                condominio.modalidad_mora = modalidad_mora
                condominio.tasa_mora_anual = tasa_mora_anual
                condominio.fundamento_tasa_mora = fundamento_tasa_mora
                condominio.estimado_personas_departamento = estimado_personas

                if portada:
                    condominio.portada = portada

                condominio.save()

            return redirect("condominios_lista")

        return render(request, "core/condominios/editar.html", {
            "usuario_actual": usuario_actual,
            "condominio": condominio,
            "ciudades": ciudades,
            "cantidad_edificios": condominio.edificios_set.count(),
            "errores": errores,
            "datos": request.POST,
            "modalidad_mora": modalidad_mora,
            **_contexto_edificios_nuevos(condominio),
        })

    return render(request, "core/condominios/editar.html", {
        "usuario_actual": usuario_actual,
        "condominio": condominio,
        "ciudades": ciudades,
        "cantidad_edificios": condominio.edificios_set.count(),
        "modalidad_mora": condominio.modalidad_mora,
        **_contexto_edificios_nuevos(condominio),
    })


# ============================== EDIFICIOS DE UN CONDOMINIO ==============================

@login_required
def edificios_lista(request, condominio_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_condominio(usuario_actual):
        return redirect("inicio")

    condominio = get_object_or_404(
        Condominio,
        id=condominio_id
    )

    if es_administrador(usuario_actual):

        if not usuario_actual.puede_acceder_condominio(condominio.id):
            return redirect("condominios_lista")

    edificios = list(condominio.edificios_set.prefetch_related(
        Prefetch(
            "unidades",
            queryset=Unidad.objects.only("edificio_id", "piso", "posicion", "activo"),
        )
    ).annotate(
        total_unidades=Count("unidades", distinct=True),
        unidades_activas=Count("unidades", filter=Q(unidades__activo=True), distinct=True),
    ).order_by("numero", "pk"))
    for edificio in edificios:
        posiciones = edificio.posiciones_validas()
        activas_por_posicion = {
            (unidad.piso, unidad.posicion): unidad.activo
            for unidad in edificio.unidades.all()
        }
        edificio.plano_pisos = []
        for piso in range(edificio.numero_pisos or 0, 0, -1):
            posiciones_piso = sorted(
                posicion for piso_configurado, posicion in posiciones
                if piso_configurado == piso
            )
            unidades_piso = [
                {"posicion": posicion, "activa": activas_por_posicion.get((piso, posicion), False)}
                for posicion in posiciones_piso
            ]
            edificio.plano_pisos.append({
                "numero": piso,
                "unidades": unidades_piso,
                "activas": sum(unidad["activa"] for unidad in unidades_piso),
            })
    return render(request, "core/condominios/edificios.html", {
        "usuario_actual": usuario_actual,
        "condominio": condominio,
        "edificios": edificios,
        # Los inactivos se muestran aparte, al final, para no mezclarlos con los que están en uso
        "edificios_activos": [edificio for edificio in edificios if edificio.activo],
        "edificios_inactivos": [edificio for edificio in edificios if not edificio.activo],
    })


# ============================== EDITAR EDIFICIO ==============================

@login_required
def edificio_editar(request, edificio_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_condominio(usuario_actual):
        return redirect("inicio")

    edificio = get_object_or_404(
        Edificio.objects.select_related("condominio"),
        id=edificio_id
    )

    condominio = edificio.condominio

    if es_administrador(usuario_actual):

        if not usuario_actual.puede_acceder_condominio(condominio.id):
            return redirect("condominios_lista")

    valores_formulario = {
        "nombre": edificio.nombre,
        "numero_pisos": edificio.numero_pisos or "",
        "viviendas_por_piso": edificio.viviendas_por_piso or "",
        "subterraneo": edificio.subterraneo,
    }
    posiciones_formulario = edificio.posiciones_omitidas or {}
    posiciones_inactivas = list(
        edificio.unidades.filter(activo=False).values_list("piso", "posicion")
    )

    if request.method == "POST":
        nombre = request.POST.get("nombre", "").strip()
        numero_pisos = request.POST.get(
            "numero_pisos",
            ""
        ).strip()
        viviendas_por_piso = request.POST.get(
            "viviendas_por_piso",
            ""
        ).strip()
        subterraneo = request.POST.get(
            "subterraneo"
        ) == "on"
        valores_formulario = {
            "nombre": nombre,
            "numero_pisos": numero_pisos,
            "viviendas_por_piso": viviendas_por_piso,
            "subterraneo": subterraneo,
        }

        errores = []

        if not nombre:
            errores.append(
                "Debes ingresar el nombre del edificio."
            )

        try:
            pisos = int(numero_pisos)

            if pisos < 2 or pisos > 20:
                errores.append(
                    "El número de pisos debe estar entre 2 y 20."
                )

        except (TypeError, ValueError):
            pisos = None
            errores.append(
                "El número de pisos no es válido."
            )

        try:
            viviendas = int(viviendas_por_piso)

            if viviendas < 1 or viviendas > MAX_VIVIENDAS_POR_PISO:
                errores.append(
                    f"Las viviendas por piso deben estar entre 1 y {MAX_VIVIENDAS_POR_PISO}."
                )

        except (TypeError, ValueError):
            viviendas = None
            errores.append(
                "La cantidad de viviendas no es válida."
            )

        if (
            viviendas
            and viviendas > MAX_VIVIENDAS_COMPACTO
            and edificio.condominio.formato_numeracion in FORMATOS_CORTOS
        ):
            errores.append(
                f"Este condominio usa una numeración corta, que admite hasta {MAX_VIVIENDAS_COMPACTO} "
                "viviendas por piso: con más, dos unidades podrían quedar con el mismo número."
            )

        try:
            posiciones_enviadas = json.loads(request.POST.get("posiciones_omitidas", "{}") or "{}")
            if not isinstance(posiciones_enviadas, dict):
                raise ValueError
            omitidas_limpias = {}
            if pisos and viviendas:
                for piso_texto, posiciones in posiciones_enviadas.items():
                    piso = int(piso_texto)
                    if not 1 <= piso <= pisos or not isinstance(posiciones, list):
                        raise ValueError
                    lista = sorted({int(posicion) for posicion in posiciones})
                    if any(not 1 <= posicion <= viviendas for posicion in lista):
                        raise ValueError
                    if lista:
                        omitidas_limpias[str(piso)] = lista
                total_unidades = pisos * viviendas - sum(map(len, omitidas_limpias.values()))
                if total_unidades < 1:
                    errores.append("La configuración debe conservar al menos una unidad.")
                posiciones_formulario = omitidas_limpias
        except (TypeError, ValueError):
            errores.append("No se pudo leer la distribución por piso. Revísala e inténtalo de nuevo.")

        if not errores:

            configuracion_anterior = (
                edificio.numero_pisos,
                edificio.viviendas_por_piso,
                edificio.posiciones_omitidas or {},
            )
            posiciones_anteriores = edificio.posiciones_validas()
            with transaction.atomic():
                edificio.nombre = nombre
                edificio.numero_pisos = pisos
                edificio.viviendas_por_piso = viviendas
                edificio.posiciones_omitidas = omitidas_limpias
                edificio.subterraneo = subterraneo
                edificio.save()

                creadas, desactivadas, reactivadas = edificio.sincronizar_unidades(
                    configuracion_anterior[:2], posiciones_anteriores=posiciones_anteriores
                )
                if creadas or desactivadas or reactivadas:
                    messages.info(
                        request,
                        f"Se agregaron {creadas} unidades, se desactivaron "
                        f"{desactivadas} y se reactivaron {reactivadas} según "
                        "la nueva configuración. Las unidades desactivadas conservan su historial.",
                    )

            return redirect(
                "edificios_lista",
                condominio_id=condominio.id
            )

        return render(
            request,
            "core/condominios/edificios_editar.html",
            {
                "usuario": usuario_actual,
                "edificio": edificio,
                "condominio": condominio,
                "errores": errores,
                "valores_formulario": valores_formulario,
                "posiciones_formulario": posiciones_formulario,
                "posiciones_inactivas": posiciones_inactivas,
                "max_viviendas": MAX_VIVIENDAS_POR_PISO,
            }
        )

    return render(
        request,
        "core/condominios/edificios_editar.html",
        {
            "usuario": usuario_actual,
            "edificio": edificio,
            "condominio": condominio,
            "valores_formulario": valores_formulario,
            "posiciones_formulario": posiciones_formulario,
            "posiciones_inactivas": posiciones_inactivas,
            "max_viviendas": MAX_VIVIENDAS_POR_PISO,
        }
    )


# ============================== UNIDADES DE UN EDIFICIO ==============================

@login_required
def unidades_lista(request, edificio_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_condominio(usuario_actual):
        return redirect("inicio")

    edificio = get_object_or_404(
        Edificio.objects.select_related("condominio"),
        id=edificio_id
    )

    if es_administrador(usuario_actual):

        if not usuario_actual.puede_acceder_condominio(edificio.condominio_id):
            return redirect("condominios_lista")

    unidades = edificio.unidades.select_related(
        "dueno",
        "arrendatario"
    ).order_by(
        "-activo",
        "piso",
        "posicion",
        "pk",
    )
    total_activas = edificio.unidades.filter(activo=True).count()
    total_inactivas = edificio.unidades.filter(activo=False).count()
    paginacion = paginar(request, unidades)

    return render(
        request,
        "core/condominios/unidades.html",
        {
            "usuario_actual": usuario_actual,
            "edificio": edificio,
            "condominio": edificio.condominio,
            "unidades": paginacion["page_obj"],
            "total_activas": total_activas,
            "total_inactivas": total_inactivas,
            **paginacion,
        }
    )


# ============================== EDITAR UNIDAD ==============================

@login_required
def unidad_editar(request, unidad_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_condominio(usuario_actual):
        return redirect("inicio")

    unidad = get_object_or_404(
        Unidad.objects.select_related(
            "edificio__condominio",
            "dueno",
            "arrendatario"
        ),
        id=unidad_id
    )

    condominio = unidad.edificio.condominio

    if es_administrador(usuario_actual):

        if not usuario_actual.puede_acceder_condominio(condominio.id):
            return redirect("condominios_lista")

    condominios_visibles = usuario_actual.condominios_asignados().filter(activo=True)
    residentes_visibles = (
        Q(condominio__in=condominios_visibles)
        | Q(unidades_propias__edificio__condominio__in=condominios_visibles)
        | Q(unidades_arrendadas__edificio__condominio__in=condominios_visibles)
    )

    if request.method == "POST":
        dueno_id = request.POST.get(
            "dueno_id",
            ""
        ).strip()

        arrendatario_id = request.POST.get(
            "arrendatario_id",
            ""
        ).strip()

        errores = []
        dueno = None
        arrendatario = None

        if dueno_id:

            try:
                dueno = Usuario.objects.filter(
                    residentes_visibles,
                    id=int(dueno_id),
                    activo=True,
                    rol=Usuario.Rol.RESIDENTE
                ).distinct().get()

            except (
                Usuario.DoesNotExist,
                ValueError
            ):
                errores.append(
                    "El propietario seleccionado no es válido."
                )

        if arrendatario_id:

            try:
                arrendatario = Usuario.objects.filter(
                    residentes_visibles,
                    id=int(arrendatario_id),
                    activo=True,
                    rol=Usuario.Rol.RESIDENTE
                ).distinct().get()

            except (
                Usuario.DoesNotExist,
                ValueError
            ):
                errores.append(
                    "El arrendatario seleccionado no es válido."
                )

        if not errores:

            unidad.dueno = dueno
            unidad.arrendatario = arrendatario
            unidad.propietario_vive = bool(dueno and request.POST.get("propietario_vive") == "on")

            unidad.save()

            return redirect(
                "unidades_lista",
                edificio_id=unidad.edificio.id
            )

        return render(
            request,
            "core/condominios/unidad_editar.html",
            {
                "usuario_actual": usuario_actual,
                "unidad": unidad,
                "errores": errores,
            }
        )

    return render(
        request,
        "core/condominios/unidad_editar.html",
        {
            "usuario_actual": usuario_actual,
            "unidad": unidad,
        }
    )


@login_required
@require_GET
def unidad_residentes_buscar(request, unidad_id):
    """Busca residentes disponibles para asignar como dueño o arrendatario."""
    usuario_actual = obtener_usuario(request)
    if not puede_gestionar_condominio(usuario_actual):
        return JsonResponse({"resultados": []}, status=403)

    unidad = get_object_or_404(
        Unidad.objects.select_related("edificio__condominio"), pk=unidad_id
    )
    condominio = unidad.edificio.condominio
    if not usuario_actual.puede_acceder_condominio(condominio.pk):
        return JsonResponse({"resultados": []}, status=403)

    consulta = request.GET.get("q", "").strip()
    if len(consulta) < 2:
        return JsonResponse({"resultados": []})

    condominios_visibles = usuario_actual.condominios_asignados().filter(activo=True)
    relacionados = (
        Q(condominio__in=condominios_visibles)
        | Q(unidades_propias__edificio__condominio__in=condominios_visibles)
        | Q(unidades_arrendadas__edificio__condominio__in=condominios_visibles)
    )
    residentes = Usuario.objects.filter(
        relacionados, activo=True, rol=Usuario.Rol.RESIDENTE
    )
    campos = (
        "nombre", "nombre2", "apellido", "apellido2", "rut", "email"
    )
    for termino in consulta.split():
        coincidencia = Q()
        for campo in campos:
            coincidencia |= Q(**{f"{campo}__icontains": termino})
        residentes = residentes.filter(coincidencia)

    resultados = []
    for residente in residentes.select_related("condominio").distinct().order_by(
        "apellido", "apellido2", "nombre", "id"
    )[:20]:
        nombre = " ".join(
            parte for parte in (
                residente.nombre, residente.nombre2,
                residente.apellido, residente.apellido2,
            ) if parte
        )
        resultados.append({
            "id": residente.pk,
            "nombre": nombre,
            "rut": residente.rut or "Sin RUT",
            "condominio": residente.condominio.nombre if residente.condominio_id else "",
        })
    return JsonResponse({"resultados": resultados})


# ============================== ÁREAS COMUNES ==============================

@login_required
def areas_comunes_selector(request):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")

    condominios = usuario_actual.condominios_asignados().filter(activo=True).annotate(
        total_areas_comunes=Count("areas_comunes")
    ).order_by("nombre")

    if condominios.count() == 1:
        return redirect(
            "areas_comunes_lista",
            condominio_id=condominios.first().id,
        )

    return render(
        request,
        "core/areas_comunes/condominios.html",
        {
            "usuario_actual": usuario_actual,
            "condominios": condominios,
        },
    )


@login_required
def areas_comunes_lista(request, condominio_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")

    condominio = get_object_or_404(
        Condominio,
        id=condominio_id
    )

    if not usuario_actual.puede_acceder_condominio(condominio.id):
        return redirect("condominios_lista")

    areas = AreaComun.objects.filter(
        condominio=condominio
    ).prefetch_related(
        "horarios"
    ).order_by(
        "nombre"
    )
    busqueda = request.GET.get("q", "").strip()
    if busqueda:
        areas = areas.filter(Q(nombre__icontains=busqueda) | Q(descripcion__icontains=busqueda))

    return render(
        request,
        "core/areas_comunes/lista.html",
        {
            "usuario_actual": usuario_actual,
            "condominio": condominio,
            "areas": areas,
            "busqueda": busqueda,
        }
    )


# ============================== CREAR ÁREA COMÚN ==============================

@login_required
def area_comun_crear(request, condominio_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")

    condominio = get_object_or_404(
        Condominio,
        id=condominio_id
    )

    if not usuario_actual.puede_acceder_condominio(condominio.id):
        return redirect("condominios_lista")

    if request.method == "POST":

        nombre = request.POST.get(
            "nombre",
            ""
        ).strip()

        descripcion = request.POST.get(
            "descripcion",
            ""
        ).strip()

        reglas = request.POST.get("reglas", "").replace("\r\n", "\n").strip()

        capacidad = request.POST.get(
            "capacidad",
            ""
        ).strip()

        reservable = request.POST.get(
            "reservable"
        ) == "on"

        requiere_gastos_al_dia = request.POST.get(
            "requiere_gastos_al_dia"
        ) == "on"

        requiere_reserva = request.POST.get(
            "requiere_reserva"
        ) == "on"

        permite_reservas_consecutivas = request.POST.get(
            "permite_reservas_consecutivas"
        ) == "on"

        duracion_maxima = request.POST.get(
            "duracion_maxima",
            ""
        ).strip()

        permite_multiples_reservas_por_unidad_dia = request.POST.get(
            "permite_multiples_reservas_por_unidad_dia"
        ) == "on"

        dias_anticipacion_maxima = request.POST.get(
            "dias_anticipacion_maxima",
            ""
        ).strip()

        errores = []
        if len(reglas) > 5000:
            errores.append("Las reglas de uso no pueden superar los 5.000 caracteres.")

        if not nombre:
            errores.append(
                "Debes ingresar el nombre del área común."
            )

        capacidad_numero = None

        if capacidad:

            try:
                capacidad_numero = int(capacidad)

                if capacidad_numero < 1:
                    errores.append(
                        "La capacidad debe ser mayor a 0."
                    )

            except ValueError:
                errores.append(
                    "La capacidad debe ser un número válido."
                )

        duracion_maxima_numero = None

        if duracion_maxima:

            try:
                duracion_maxima_numero = int(
                    duracion_maxima
                )

                if duracion_maxima_numero < 1:
                    errores.append(
                        "La duración máxima debe ser mayor a 0 horas."
                    )

            except ValueError:
                errores.append(
                    "La duración máxima debe ser un número válido."
                )

        dias_anticipacion_numero = None

        if dias_anticipacion_maxima:

            try:
                dias_anticipacion_numero = int(
                    dias_anticipacion_maxima
                )

                if dias_anticipacion_numero < 1:
                    errores.append(
                        "Los días de anticipación deben ser mayores a 0."
                    )

            except ValueError:
                errores.append(
                    "Los días de anticipación deben ser un número válido."
                )

        if AreaComun.objects.filter(
            condominio=condominio,
            nombre__iexact=nombre
        ).exists():

            errores.append(
                "Ya existe un área común con ese nombre en este condominio."
            )

        if not errores:

            AreaComun.objects.create(
                condominio=condominio,
                nombre=nombre,
                descripcion=descripcion,
                reglas=reglas,
                capacidad=capacidad_numero,
                reservable=reservable,
                requiere_gastos_al_dia=requiere_gastos_al_dia,
                requiere_reserva=requiere_reserva,
                permite_reservas_consecutivas=permite_reservas_consecutivas,
                duracion_maxima=duracion_maxima_numero,
                permite_multiples_reservas_por_unidad_dia=permite_multiples_reservas_por_unidad_dia,
                dias_anticipacion_maxima=dias_anticipacion_numero,
            )

            return redirect(
                "areas_comunes_lista",
                condominio_id=condominio.id
            )

        return render(
            request,
            "core/areas_comunes/crear.html",
            {
                "usuario_actual": usuario_actual,
                "condominio": condominio,
                "errores": errores,
                "datos": request.POST,
            }
        )

    return render(
        request,
        "core/areas_comunes/crear.html",
        {
            "usuario_actual": usuario_actual,
            "condominio": condominio,
        }
    )


# ============================== INFORMACIÓN DE ÁREAS COMUNES ==============================

DIAS_SEMANA = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


def resumir_horarios(horarios):
    """
    Agrupa los horarios semanales para mostrarlos cortos:
    [lun..dom 12:00-23:00] -> ["Lunes a domingo · 12:00 a 23:00"].
    """
    por_tramo = {}
    for h in horarios:
        tramo = (h.hora_inicio.strftime("%H:%M"), h.hora_fin.strftime("%H:%M"))
        por_tramo.setdefault(tramo, set()).add(h.dia_semana)
    lineas = []
    for (inicio, fin), dias in sorted(por_tramo.items(), key=lambda t: (min(t[1]), t[0])):
        dias = sorted(dias)
        grupos, grupo = [], [dias[0]]
        for d in dias[1:]:
            if d == grupo[-1] + 1:
                grupo.append(d)
            else:
                grupos.append(grupo); grupo = [d]
        grupos.append(grupo)
        partes = []
        for g in grupos:
            if len(g) == 1:
                partes.append(DIAS_SEMANA[g[0]])
            elif len(g) == 2:
                partes.append(f"{DIAS_SEMANA[g[0]]} y {DIAS_SEMANA[g[1]]}")
            else:
                partes.append(f"{DIAS_SEMANA[g[0]]} a {DIAS_SEMANA[g[-1]]}")
        texto = ", ".join(partes)
        lineas.append(f"{texto[:1].upper()}{texto[1:]} · {inicio} a {fin}")
    return lineas


@login_required
def areas_comunes_info(request):
    """Información de las áreas comunes para residentes: descripción, horarios y reglas de uso."""
    from reglamentos.permisos import condominios_visibles

    usuario_actual = obtener_usuario(request)
    condominios = list(condominios_visibles(usuario_actual).order_by("nombre")) if usuario_actual else []
    if not condominios:
        return render(request, "core/areas_comunes/informacion.html", {"usuario_actual": usuario_actual, "condominios": []})
    elegido = request.GET.get("condominio", "")
    condominio = next((c for c in condominios if str(c.pk) == elegido), condominios[0])
    areas = (
        AreaComun.objects.filter(condominio=condominio, activo=True)
        .select_related("costo").prefetch_related("horarios").order_by("nombre")
    )
    busqueda = " ".join(request.GET.get("q", "").split())
    if busqueda:
        areas = areas.filter(nombre__icontains=busqueda)
    fichas = [
        {"area": area, "horarios": resumir_horarios(area.horarios.all()), "reglas": area.lista_reglas}
        for area in areas
    ]
    return render(request, "core/areas_comunes/informacion.html", {
        "usuario_actual": usuario_actual,
        "condominios": condominios,
        "condominio": condominio,
        "fichas": fichas,
        "busqueda": busqueda,
        "puede_gestionar": puede_gestionar_areas(usuario_actual),
    })


# ============================== EDITAR ÁREA COMÚN ==============================

@login_required
def area_comun_editar(request, area_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")

    area = get_object_or_404(
        AreaComun.objects.select_related(
            "condominio"
        ),
        id=area_id
    )

    condominio = area.condominio

    if not usuario_actual.puede_acceder_condominio(condominio.id):
        return redirect("condominios_lista")

    if request.method == "POST":

        nombre = request.POST.get(
            "nombre",
            ""
        ).strip()

        descripcion = request.POST.get(
            "descripcion",
            ""
        ).strip()

        reglas = request.POST.get("reglas", "").replace("\r\n", "\n").strip()

        capacidad = request.POST.get(
            "capacidad",
            ""
        ).strip()

        reservable = request.POST.get(
            "reservable"
        ) == "on"

        requiere_gastos_al_dia = request.POST.get(
            "requiere_gastos_al_dia"
        ) == "on"

        requiere_reserva = request.POST.get(
            "requiere_reserva"
        ) == "on"

        permite_reservas_consecutivas = request.POST.get(
            "permite_reservas_consecutivas"
        ) == "on"

        duracion_maxima = request.POST.get(
            "duracion_maxima",
            ""
        ).strip()

        permite_multiples_reservas_por_unidad_dia = request.POST.get(
            "permite_multiples_reservas_por_unidad_dia"
        ) == "on"

        dias_anticipacion_maxima = request.POST.get(
            "dias_anticipacion_maxima",
            ""
        ).strip()

        errores = []
        if len(reglas) > 5000:
            errores.append("Las reglas de uso no pueden superar los 5.000 caracteres.")

        if not nombre:
            errores.append(
                "Debes ingresar el nombre del área común."
            )

        capacidad_numero = None

        if capacidad:

            try:
                capacidad_numero = int(capacidad)

                if capacidad_numero < 1:
                    errores.append(
                        "La capacidad debe ser mayor a 0."
                    )

            except ValueError:
                errores.append(
                    "La capacidad debe ser un número válido."
                )

        duracion_maxima_numero = None

        if duracion_maxima:

            try:
                duracion_maxima_numero = int(
                    duracion_maxima
                )

                if duracion_maxima_numero < 1:
                    errores.append(
                        "La duración máxima debe ser mayor a 0 horas."
                    )

            except ValueError:
                errores.append(
                    "La duración máxima debe ser un número válido."
                )

        dias_anticipacion_numero = None

        if dias_anticipacion_maxima:

            try:
                dias_anticipacion_numero = int(
                    dias_anticipacion_maxima
                )

                if dias_anticipacion_numero < 1:
                    errores.append(
                        "Los días de anticipación deben ser mayores a 0."
                    )

            except ValueError:
                errores.append(
                    "Los días de anticipación deben ser un número válido."
                )

        if AreaComun.objects.filter(
            condominio=condominio,
            nombre__iexact=nombre
        ).exclude(
            id=area.id
        ).exists():

            errores.append(
                "Ya existe otra área común con ese nombre en este condominio."
            )

        if not errores:

            area.nombre = nombre
            area.descripcion = descripcion
            area.reglas = reglas
            area.capacidad = capacidad_numero
            area.reservable = reservable
            area.requiere_gastos_al_dia = requiere_gastos_al_dia
            area.requiere_reserva = requiere_reserva
            area.permite_reservas_consecutivas = (
                permite_reservas_consecutivas
            )
            area.duracion_maxima = duracion_maxima_numero
            area.permite_multiples_reservas_por_unidad_dia = permite_multiples_reservas_por_unidad_dia
            area.dias_anticipacion_maxima = (
                dias_anticipacion_numero
            )

            area.save()

            return redirect(
                "areas_comunes_lista",
                condominio_id=condominio.id
            )

        return render(
            request,
            "core/areas_comunes/editar.html",
            {
                "usuario_actual": usuario_actual,
                "condominio": condominio,
                "area": area,
                "errores": errores,
                "datos": request.POST,
            }
        )

    return render(
        request,
        "core/areas_comunes/editar.html",
        {
            "usuario_actual": usuario_actual,
            "condominio": condominio,
            "area": area,
        }
    )


@login_required
def area_comun_cambiar_estado(request, area_id):
    usuario_actual = obtener_usuario(request)
    if request.method != "POST" or not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")

    area = get_object_or_404(
        AreaComun.objects.select_related("condominio"),
        pk=area_id,
    )
    if not usuario_actual.puede_acceder_condominio(area.condominio_id):
        return redirect("areas_comunes_selector")

    area.activo = not area.activo
    area.save(update_fields=["activo"])
    if area.activo:
        messages.success(
            request,
            f"{area.nombre} está activa nuevamente y conserva sus horarios configurados.",
        )
    else:
        messages.success(
            request,
            f"{area.nombre} quedó desactivada. No se aceptarán nuevas reservas; sus horarios e historial se conservaron.",
        )
    return redirect("areas_comunes_lista", condominio_id=area.condominio_id)


# ============================== CONFIGURAR HORARIOS ==============================

@login_required
def area_comun_horarios(request, area_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")

    area = get_object_or_404(
        AreaComun.objects.select_related(
            "condominio"
        ),
        id=area_id
    )

    condominio = area.condominio

    if not usuario_actual.puede_acceder_condominio(condominio.id):
        return redirect("condominios_lista")

    horarios = area.horarios.all()
    cierres_fecha = area.cierres_fecha.filter(activo=True).select_related("mantenimiento").order_by("fecha")

    if request.method == "POST":

        dia_semana = request.POST.get(
            "dia_semana",
            ""
        ).strip()

        hora_inicio = request.POST.get(
            "hora_inicio",
            ""
        ).strip()

        hora_fin = request.POST.get(
            "hora_fin",
            ""
        ).strip()

        errores = []

        dia_numero = None

        try:
            dia_numero = int(dia_semana)

            if dia_numero < 0 or dia_numero > 6:
                errores.append(
                    "El día seleccionado no es válido."
                )

        except ValueError:
            errores.append(
                "Debes seleccionar un día válido."
            )

        if not hora_inicio:
            errores.append(
                "Debes indicar la hora de inicio."
            )

        if not hora_fin:
            errores.append(
                "Debes indicar la hora de término."
            )

        horario = None

        if not errores:

            horario = HorarioAreaComun(
                area_comun=area,
                dia_semana=dia_numero,
                hora_inicio=hora_inicio,
                hora_fin=hora_fin,
            )

            try:
                horario.full_clean()

            except ValidationError as error:
                errores.extend(error.messages)

        if not errores and horario:

            horarios_existentes = HorarioAreaComun.objects.filter(
                area_comun=area,
                dia_semana=dia_numero,
                hora_inicio__lt=horario.hora_fin,
                hora_fin__gt=horario.hora_inicio,
            )

            if horarios_existentes.exists():

                errores.append(
                    "El horario se cruza con otro horario existente para ese día."
                )

        if not errores:

            horario.save()

            return redirect(
                "area_comun_horarios",
                area_id=area.id
            )

        horarios = area.horarios.all()

        return render(
            request,
            "core/areas_comunes/horarios.html",
            {
                "usuario_actual": usuario_actual,
                "condominio": condominio,
                "area": area,
                "horarios": horarios,
                "cierres_fecha": cierres_fecha,
                "hoy": timezone.localdate().isoformat(),
                "errores": errores,
                "datos": request.POST,
            }
        )

    return render(
        request,
        "core/areas_comunes/horarios.html",
        {
            "usuario_actual": usuario_actual,
            "condominio": condominio,
            "area": area,
            "horarios": horarios,
            "cierres_fecha": cierres_fecha,
            "hoy": timezone.localdate().isoformat(),
        }
    )


@login_required
@transaction.atomic
def area_comun_cierre_crear(request, area_id):
    usuario_actual = obtener_usuario(request)
    if request.method != "POST" or not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")
    area = get_object_or_404(AreaComun.objects.select_for_update().select_related("condominio"), pk=area_id)
    if not usuario_actual.puede_acceder_condominio(area.condominio_id):
        return redirect("condominios_lista")
    fecha_texto = request.POST.get("fecha", "").strip()
    motivo = request.POST.get("motivo", "").strip()
    try:
        fecha_cierre = date.fromisoformat(fecha_texto)
    except ValueError:
        messages.error(request, "Indica una fecha válida para el cierre.")
        return redirect("area_comun_horarios", area_id=area.pk)
    if fecha_cierre < timezone.localdate():
        messages.error(request, "El cierre debe corresponder a hoy o a una fecha futura.")
    elif not motivo:
        messages.error(request, "Indica el motivo del cierre para informar a los residentes.")
    elif CierreAreaComun.objects.filter(area_comun=area, fecha=fecha_cierre, activo=True).exists():
        messages.warning(request, "Esta área ya tiene un cierre activo para esa fecha.")
    else:
        _, canceladas = crear_cierre_area(area, fecha_cierre, motivo[:240], actor=usuario_actual)
        texto = f"Cierre guardado para el {fecha_cierre:%d/%m/%Y}."
        if canceladas:
            texto += f" Se cancelaron {canceladas} reserva(s) y se notificó a sus residentes."
        messages.success(request, texto)
    return redirect("area_comun_horarios", area_id=area.pk)


@login_required
def area_comun_cierre_eliminar(request, cierre_id):
    usuario_actual = obtener_usuario(request)
    if request.method != "POST" or not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")
    cierre = get_object_or_404(CierreAreaComun.objects.select_related("area_comun__condominio"), pk=cierre_id)
    area = cierre.area_comun
    if not usuario_actual.puede_acceder_condominio(area.condominio_id):
        return redirect("condominios_lista")
    if cierre.mantenimiento_id:
        messages.error(request, "Este cierre depende de una mantención. Edita la mantención para cambiarlo.")
    else:
        cierre.activo = False
        cierre.save(update_fields=["activo", "actualizado"])
        messages.success(request, "Se quitó el cierre. Las reservas canceladas se mantienen en el historial.")
    return redirect("area_comun_horarios", area_id=area.pk)


# ============================== ACTUALIZAR HORARIO ==============================

@login_required
def area_comun_horario_actualizar(request, horario_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_areas(usuario_actual):
        return JsonResponse(
            {
                "ok": False,
                "error": "No tienes permisos para realizar esta acción."
            },
            status=403
        )

    horario = get_object_or_404(
        HorarioAreaComun.objects.select_related(
            "area_comun__condominio"
        ),
        id=horario_id
    )

    area = horario.area_comun
    condominio = area.condominio

    if not usuario_actual.puede_acceder_condominio(condominio.id):
        return JsonResponse(
            {
                "ok": False,
                "error": "No puedes modificar horarios de este condominio."
            },
            status=403
        )

    if request.method != "POST":
        return JsonResponse(
            {
                "ok": False,
                "error": "Método no permitido."
            },
            status=405
        )

    try:
        data = json.loads(request.body)

        dia_numero = int(
            data.get("dia_semana")
        )

        hora_inicio = time.fromisoformat(
            data.get("hora_inicio")
        )

        hora_fin = time.fromisoformat(
            data.get("hora_fin")
        )

    except (
        TypeError,
        ValueError,
        json.JSONDecodeError
    ):
        return JsonResponse(
            {
                "ok": False,
                "error": "Los datos del horario no son válidos."
            },
            status=400
        )

    if dia_numero < 0 or dia_numero > 6:
        return JsonResponse(
            {
                "ok": False,
                "error": "El día seleccionado no es válido."
            },
            status=400
        )

    if hora_fin <= hora_inicio:
        return JsonResponse(
            {
                "ok": False,
                "error": "La hora de término debe ser posterior a la hora de inicio."
            },
            status=400
        )

    existe_cruce = HorarioAreaComun.objects.filter(
        area_comun=area,
        dia_semana=dia_numero,
        hora_inicio__lt=hora_fin,
        hora_fin__gt=hora_inicio,
    ).exclude(
        id=horario.id
    ).exists()

    if existe_cruce:
        return JsonResponse(
            {
                "ok": False,
                "error": "El horario se cruza con otro horario existente para ese día."
            },
            status=409
        )

    horario.dia_semana = dia_numero
    horario.hora_inicio = hora_inicio
    horario.hora_fin = hora_fin

    try:
        horario.full_clean()

    except ValidationError as error:
        return JsonResponse(
            {
                "ok": False,
                "error": " ".join(error.messages)
            },
            status=400
        )

    with transaction.atomic():
        horario.save(
            update_fields=[
                "dia_semana",
                "hora_inicio",
                "hora_fin",
            ]
        )
        reservas_canceladas = cancelar_reservas_fuera_de_horario(
            area,
            actor=usuario_actual,
        )

    mensaje = (
        f"Horario actualizado. Se cancelaron {reservas_canceladas} reserva(s) "
        "futura(s) que quedaron fuera de la disponibilidad; se notificó a sus residentes."
        if reservas_canceladas
        else "Horario actualizado. No hubo reservas futuras que cancelar."
    )

    return JsonResponse(
        {
            "ok": True,
            "dia_semana": horario.dia_semana,
            "hora_inicio": horario.hora_inicio.strftime("%H:%M"),
            "hora_fin": horario.hora_fin.strftime("%H:%M"),
            "reservas_canceladas": reservas_canceladas,
            "mensaje": mensaje,
        }
    )


# ============================== ELIMINAR HORARIO ==============================

@login_required
def area_comun_horario_eliminar(request, horario_id):
    usuario_actual = obtener_usuario(request)

    if not puede_gestionar_areas(usuario_actual):
        return redirect("inicio")

    horario = get_object_or_404(
        HorarioAreaComun.objects.select_related(
            "area_comun__condominio"
        ),
        id=horario_id
    )

    area = horario.area_comun
    condominio = area.condominio

    if not usuario_actual.puede_acceder_condominio(condominio.id):
        return redirect("condominios_lista")

    if request.method == "POST":
        with transaction.atomic():
            horario.delete()
            reservas_canceladas = cancelar_reservas_fuera_de_horario(
                area,
                actor=usuario_actual,
            )
        mensaje = (
            f"Horario eliminado. Se cancelaron {reservas_canceladas} reserva(s) "
            "futura(s) que quedaron fuera de la disponibilidad; se notificó a sus residentes."
            if reservas_canceladas
            else "Horario eliminado. No hubo reservas futuras que cancelar."
        )
        return JsonResponse({
            "ok": True,
            "reservas_canceladas": reservas_canceladas,
            "mensaje": mensaje,
        })

    return redirect(
        "area_comun_horarios",
        area_id=area.id
    )


# ============================== CREAR RESERVACIÓN ==============================

@login_required
def reservacion_crear(request):
    """
    Permite crear una reserva para un área común.

    Se validan:
    - Que el área permita reservas.
    - Que el usuario pertenezca al condominio.
    - Que exista una unidad válida.
    - Que la fecha no esté en el pasado.
    - Que se respete la anticipación máxima.
    - Que la duración máxima no sea superada.
    - Que la reserva esté completamente dentro
      del horario configurado para el área.
    - Que no exista otra reserva que se cruce.
    """

    usuario_actual = obtener_usuario(request)

    if not usuario_actual.condominios_asignados().exists():
        return redirect("inicio")

    condominios = usuario_actual.condominios_asignados()

    # ============================== ÁREAS DISPONIBLES ==============================

    areas = AreaComun.objects.filter(
        condominio__in=condominios,
        reservable=True,
        activo=True,
    ).prefetch_related(
        "horarios"
    ).order_by(
        "nombre"
    )

    # ============================== UNIDADES DISPONIBLES ==============================

    if es_residente(usuario_actual):

        unidades = Unidad.objects.filter(
            edificio__condominio__in=condominios
        ).filter(
            dueno=usuario_actual
        ) | Unidad.objects.filter(
            edificio__condominio__in=condominios,
            arrendatario=usuario_actual
        )

        unidades = unidades.select_related(
            "edificio"
        ).distinct().order_by(
            "edificio__nombre",
            "piso",
            "posicion"
        )

    else:

        unidades = Unidad.objects.filter(
            edificio__condominio__in=condominios
        ).select_related(
            "edificio"
        ).order_by(
            "edificio__nombre",
            "piso",
            "posicion"
        )

    unidades = unidades.filter(activo=True, edificio__activo=True)

    if request.method == "POST":

        area_id = request.POST.get(
            "area_comun",
            ""
        ).strip()

        unidad_id = request.POST.get(
            "unidad",
            ""
        ).strip()

        fecha_reserva_texto = request.POST.get(
            "fecha_reserva",
            ""
        ).strip()

        fin_reserva_texto = request.POST.get(
            "fin_reserva",
            ""
        ).strip()

        notas = request.POST.get(
            "notas",
            ""
        ).strip()

        errores = []

        # ============================== ÁREA ==============================

        area = None

        if not area_id:

            errores.append(
                "Debes seleccionar un área común."
            )

        else:

            try:
                area = AreaComun.objects.get(
                    id=int(area_id),
                    condominio__in=condominios
                )

            except (
                AreaComun.DoesNotExist,
                ValueError
            ):
                errores.append(
                    "El área común seleccionada no es válida."
                )

        if area and not area.activo:
            errores.append(
                "El área común seleccionada está desactivada y no admite nuevas reservas."
            )
        elif area and not area.reservable:

            errores.append(
                "El área común seleccionada no permite reservas."
            )

        # ============================== UNIDAD ==============================

        unidad = None

        if not unidad_id:

            errores.append(
                "Debes seleccionar una unidad."
            )

        else:

            try:
                unidad = unidades.select_related("edificio", "edificio__condominio").filter(pk=int(unidad_id)).first()
                if not unidad:
                    raise Unidad.DoesNotExist

            except (
                Unidad.DoesNotExist,
                ValueError
            ):
                errores.append(
                    "La unidad seleccionada no es válida."
                )

        if area and unidad and unidad.edificio.condominio_id != area.condominio_id:
            errores.append("La unidad seleccionada debe pertenecer al condominio del área.")

        # Los residentes solamente pueden reservar
        # usando una unidad de la que sean propietario
        # o arrendatario.
        if (
            unidad
            and es_residente(usuario_actual)
            and unidad.dueno_id != usuario_actual.id
            and unidad.arrendatario_id != usuario_actual.id
        ):
            errores.append(
                "Solo puedes realizar reservas usando una unidad de la que seas propietario o arrendatario."
            )

        if (
            area
            and unidad
            and es_residente(usuario_actual)
            and area.requiere_gastos_al_dia
        ):
            from gastos_comunes.services import saldos_acumulados

            saldo_unidad = saldos_acumulados(
                unidad.edificio.condominio
            ).get(unidad.id, 0)
            if saldo_unidad > 0:
                errores.append(
                    "No se puede reservar esta área común porque la unidad tiene gastos comunes impagos. "
                    "Regulariza el saldo pendiente y vuelve a intentarlo."
                )

        # ============================== FECHAS ==============================

        fecha_reserva = None
        fin_reserva = None

        if not fecha_reserva_texto:

            errores.append(
                "Debes indicar la fecha y hora de inicio."
            )

        else:

            try:
                fecha_reserva = datetime.fromisoformat(
                    fecha_reserva_texto
                )

                if timezone.is_naive(fecha_reserva):
                    fecha_reserva = timezone.make_aware(
                        fecha_reserva
                    )

            except ValueError:

                errores.append(
                    "La fecha y hora de inicio no son válidas."
                )

        if not fin_reserva_texto:

            errores.append(
                "Debes indicar la fecha y hora de término."
            )

        else:

            try:
                fin_reserva = datetime.fromisoformat(
                    fin_reserva_texto
                )

                if timezone.is_naive(fin_reserva):
                    fin_reserva = timezone.make_aware(
                        fin_reserva
                    )

            except ValueError:

                errores.append(
                    "La fecha y hora de término no son válidas."
                )

        # ============================== VALIDAR ORDEN DE FECHAS ==============================

        if fecha_reserva and fin_reserva:

            if fin_reserva <= fecha_reserva:

                errores.append(
                    "La hora de término debe ser posterior a la hora de inicio."
                )

            if fecha_reserva.date() != fin_reserva.date():

                errores.append(
                    "La reserva debe comenzar y terminar el mismo día."
                )

        # ============================== VALIDAR FECHA ACTUAL ==============================

        ahora = timezone.now()

        if fecha_reserva:

            if fecha_reserva <= ahora:

                errores.append(
                    "La reserva debe comenzar en una fecha y hora futura."
                )

        # ============================== ANTICIPACIÓN MÁXIMA ==============================

        if (
            area
            and fecha_reserva
            and area.dias_anticipacion_maxima is not None
        ):

            dias_anticipacion = (
                fecha_reserva.date() - timezone.localdate(ahora)
            ).days

            if dias_anticipacion > area.dias_anticipacion_maxima:

                errores.append(
                    f"Esta área solo permite reservar con "
                    f"{area.dias_anticipacion_maxima} días de anticipación como máximo."
                )

        # ============================== DURACIÓN MÁXIMA ==============================

        if (
            area
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
            and area.duracion_maxima is not None
        ):

            duracion = fin_reserva - fecha_reserva

            duracion_maxima = timedelta(
                hours=area.duracion_maxima
            )

            if duracion > duracion_maxima:

                errores.append(
                    f"La duración máxima permitida para esta área es de "
                    f"{area.duracion_maxima} horas."
                )

        # ============================== HORARIO DEL ÁREA ==============================

        if (
            area
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
            and fecha_reserva.date() == fin_reserva.date()
        ):

            dia_semana = fecha_reserva.weekday()

            hora_inicio = fecha_reserva.time()
            hora_fin = fin_reserva.time()

            horario_valido = HorarioAreaComun.objects.filter(
                area_comun=area,
                dia_semana=dia_semana,
                hora_inicio__lte=hora_inicio,
                hora_fin__gte=hora_fin
            ).exists()

            if not horario_valido:

                errores.append(
                    "La reserva debe estar completamente dentro del horario configurado para el área común."
                )

        # ============================== RESERVAS QUE SE CRUZAN ==============================

        if (
            area
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
        ):

            reservas_existentes = Reservacion.objects.filter(
                area_comun=area,
                estado__in=[
                    Reservacion.Estado.PENDIENTE,
                    Reservacion.Estado.APROBADO,
                ],
                fecha_reserva__lt=fin_reserva,
                fin_reserva__gt=fecha_reserva,
            )

            if reservas_existentes.exists():

                errores.append(
                    "El horario seleccionado se cruza con otra reserva existente para esta área."
                )

            # Cuando las reservas consecutivas están desactivadas,
            # tampoco se permite que una reserva termine exactamente
            # cuando comienza otra.
            elif not area.permite_reservas_consecutivas:

                reserva_anterior = Reservacion.objects.filter(
                    area_comun=area,
                    estado__in=[
                        Reservacion.Estado.PENDIENTE,
                        Reservacion.Estado.APROBADO,
                    ],
                    fin_reserva=fecha_reserva,
                ).exists()

                reserva_siguiente = Reservacion.objects.filter(
                    area_comun=area,
                    estado__in=[
                        Reservacion.Estado.PENDIENTE,
                        Reservacion.Estado.APROBADO,
                    ],
                    fecha_reserva=fin_reserva,
                ).exists()

                if reserva_anterior or reserva_siguiente:

                    errores.append(
                        "Esta área no permite reservas consecutivas."
                    )

        # ============================== CREAR RESERVA ==============================

        if not errores:

            reservacion = Reservacion(
                tipo_reserva=Reservacion.Tipo.AREA_COMUN,
                usuario=usuario_actual,
                unidad=unidad,
                fecha_reserva=fecha_reserva,
                fin_reserva=fin_reserva,
                estado=Reservacion.Estado.APROBADO,
                notas=notas,
                area_comun=area,
                nombre_invitado="",
            )

            try:
                reservacion.full_clean()

            except ValidationError as error:

                errores.extend(
                    error.messages
                )

            if not errores:

                reservacion.save()

                return redirect(
                    "inicio"
                )

        return render(
            request,
            "core/reservaciones/crear.html",
            {
                "usuario_actual": usuario_actual,
                "condominios": condominios,
                "areas": areas,
                "unidades": unidades,
                "errores": errores,
                "datos": request.POST,
            }
        )

    return render(
        request,
        "core/reservaciones/crear.html",
        {
            "usuario_actual": usuario_actual,
            "condominios": condominios,
            "areas": areas,
            "unidades": unidades,
        }
    )


# ============================== RESERVACIONES ==============================
@login_required
def reservacion_disponibilidad(request):
    """
    Devuelve la disponibilidad de un área común para una semana determinada.

    Incluye:
    - Horarios configurados para el área.
    - Reservas pendientes y aprobadas.
    - Información básica de las reglas del área.
    """

    usuario_actual = obtener_usuario(request)

    if not usuario_actual:
        return JsonResponse({"error": "No se encontró el usuario actual."}, status=403)

    condominios = usuario_actual.condominios_asignados()

    area_id = request.GET.get("area_id")
    fecha_parametro = request.GET.get("fecha")

    if not area_id:
        return JsonResponse(
            {
                "error": "Debes seleccionar un área común."
            },
            status=400,
        )

    try:
        area = AreaComun.objects.select_related(
            "condominio"
        ).get(
            id=area_id
        )
    except AreaComun.DoesNotExist:
        return JsonResponse(
            {
                "error": "El área común no existe."
            },
            status=404,
        )

    # =========================================================
    # VERIFICAR QUE EL USUARIO PERTENEZCA AL CONDOMINIO
    # =========================================================

    if not condominios.filter(pk=area.condominio_id).exists():
        return JsonResponse(
            {
                "error": "No tienes acceso a esta área común."
            },
            status=403,
        )

    # =========================================================
    # FECHA DE REFERENCIA
    # =========================================================

    ahora = timezone.localtime()

    if fecha_parametro:
        try:
            fecha_referencia = datetime.strptime(
                fecha_parametro,
                "%Y-%m-%d"
            ).date()
        except ValueError:
            return JsonResponse(
                {
                    "error": "La fecha indicada no es válida."
                },
                status=400,
            )
    else:
        fecha_referencia = ahora.date()

    # =========================================================
    # OBTENER LUNES DE LA SEMANA
    # =========================================================

    lunes = (
        fecha_referencia
        - timedelta(
            days=fecha_referencia.weekday()
        )
    )

    domingo = lunes + timedelta(days=6)

    # =========================================================
    # HORARIOS CONFIGURADOS
    # =========================================================

    horarios = HorarioAreaComun.objects.filter(
        area_comun=area
    ).order_by(
        "dia_semana",
        "hora_inicio"
    )

    horarios_data = []

    for horario in horarios:

        horarios_data.append(
            {
                "id": horario.id,
                "dia_semana": horario.dia_semana,
                "hora_inicio": horario.hora_inicio.strftime(
                    "%H:%M"
                ),
                "hora_fin": horario.hora_fin.strftime(
                    "%H:%M"
                ),
            }
        )

    cierres_data = [
        {"fecha": cierre.fecha.isoformat(), "motivo": cierre.motivo}
        for cierre in CierreAreaComun.objects.filter(
            area_comun=area, activo=True, fecha__range=(lunes, domingo),
        ).order_by("fecha")
    ]

    # =========================================================
    # RESERVAS EXISTENTES
    # =========================================================

    inicio_semana = timezone.make_aware(
        datetime.combine(
            lunes,
            time.min
        )
    )

    fin_semana = timezone.make_aware(
        datetime.combine(
            domingo + timedelta(days=1),
            time.min
        )
    )

    ahora = timezone.localtime()
    reservas_vencidas = Reservacion.objects.filter(
        estado__in=[Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO],
        fin_reserva__lt=ahora,
    )
    if usuario_actual.rol != Usuario.Rol.SUPER:
        reservas_vencidas = reservas_vencidas.filter(unidad__edificio__condominio__in=condominios)
    if usuario_actual.rol == Usuario.Rol.RESIDENTE:
        reservas_vencidas = reservas_vencidas.filter(usuario=usuario_actual)
    for reserva_vencida in reservas_vencidas.only("pk", "estado"):
        reserva_vencida.estado = Reservacion.Estado.COMPLETADO
        reserva_vencida.save(update_fields=["estado"])

    reservaciones = Reservacion.objects.filter(
        area_comun=area,
        tipo_reserva=Reservacion.Tipo.AREA_COMUN,
        estado__in=[
            Reservacion.Estado.PENDIENTE,
            Reservacion.Estado.APROBADO,
        ],
        fecha_reserva__lt=fin_semana,
        fin_reserva__gt=max(inicio_semana, ahora),
    ).select_related(
        "usuario",
        "unidad",
        "unidad__edificio",
    ).order_by(
        "fecha_reserva"
    )

    reservaciones_data = []

    for reservacion in reservaciones:

        reservaciones_data.append(
            {
                "id": reservacion.id,
                "unidad_id": reservacion.unidad_id,
                "inicio": timezone.localtime(
                    reservacion.fecha_reserva
                ).isoformat(),

                "fin": timezone.localtime(
                    reservacion.fin_reserva
                ).isoformat(),

                "estado": reservacion.estado,

                "usuario": (
                    reservacion.usuario.nombre
                    + " "
                    + reservacion.usuario.apellido
                ).strip(),
            }
        )

    # =========================================================
    # REGLAS DEL ÁREA
    # =========================================================

    reglas = {
        "duracion_maxima": area.duracion_maxima,
        "permite_multiples_reservas_por_unidad_dia": (
            area.permite_multiples_reservas_por_unidad_dia
        ),
        "requiere_reserva": area.requiere_reserva,
        "permite_reservas_consecutivas": (
            area.permite_reservas_consecutivas
        ),
        "dias_anticipacion_maxima": (
            area.dias_anticipacion_maxima
        ),
        "capacidad": area.capacidad,
        "reservable": area.reservable,
        "reglas_uso": area.lista_reglas,
    }

    # =============================================RESPUESTA============================

    return JsonResponse(
        {
            "area": {
                "id": area.id,
                "nombre": area.nombre,
            },

            "semana": {
                "lunes": lunes.isoformat(),
                "domingo": domingo.isoformat(),
            },

            "horarios": horarios_data,

            "cierres": cierres_data,

            "reservaciones": reservaciones_data,

            "reglas": reglas,
        }
    )

@login_required
def reservaciones_lista(request):
    usuario_actual = obtener_usuario(request)

    es_super = es_super_administrador(usuario_actual)
    condominios = usuario_actual.condominios_asignados()
    if not condominios.exists():
        return redirect("inicio")

    # El personal consulta las reservas de su condominio; cada residente ve las suyas.
    reservaciones = Reservacion.objects.select_related(
        "usuario",
        "area_comun",
        "unidad",
        "unidad__edificio",
        "unidad__edificio__condominio",
    )

    if not es_super:
        reservaciones = reservaciones.filter(
            unidad__edificio__condominio__in=condominios
        )
    if usuario_actual.rol == Usuario.Rol.RESIDENTE:
        reservaciones = reservaciones.filter(usuario=usuario_actual)

    puede_gestionar = es_super or tiene_rol(
        usuario_actual, "Administrador", "Gestor"
    )
    condominios_filtro = usuario_actual.condominios_asignados().filter(activo=True).order_by("nombre")
    area_filtro = ""
    condominio_filtro = ""
    estado_filtro = ""
    desde = ""
    hasta = ""
    areas = AreaComun.objects.none()
    if puede_gestionar:
        condominio_filtro = request.GET.get("condominio", "").strip()
        if condominio_filtro.isdigit() and condominios_filtro.filter(pk=condominio_filtro).exists():
            reservaciones = reservaciones.filter(unidad__edificio__condominio_id=condominio_filtro)
        else:
            condominio_filtro = ""
        areas = AreaComun.objects.filter(
            condominio__in=condominios_filtro,
        ).order_by("condominio__nombre", "nombre")
        if condominio_filtro:
            areas = areas.filter(condominio_id=condominio_filtro)
        area_filtro = request.GET.get("area", "").strip()
        if area_filtro.isdigit() and areas.filter(pk=area_filtro).exists():
            reservaciones = reservaciones.filter(area_comun_id=area_filtro)
        else:
            area_filtro = ""

        estado_filtro = request.GET.get("estado", "").strip()
        if estado_filtro in Reservacion.Estado.values:
            reservaciones = reservaciones.filter(estado=estado_filtro)
        else:
            estado_filtro = ""

        desde = request.GET.get("desde", "").strip()
        hasta = request.GET.get("hasta", "").strip()
        try:
            if desde:
                reservaciones = reservaciones.filter(fecha_reserva__date__gte=date.fromisoformat(desde))
        except ValueError:
            desde = ""
        try:
            if hasta:
                reservaciones = reservaciones.filter(fecha_reserva__date__lte=date.fromisoformat(hasta))
        except ValueError:
            hasta = ""

    ahora = timezone.now()
    Reservacion.objects.filter(
        estado__in=[Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO],
        fin_reserva__lt=ahora,
    ).update(estado=Reservacion.Estado.COMPLETADO)

    filtro = request.GET.get("filtro", "proximas")
    total_proximas = reservaciones.filter(
        fin_reserva__gte=ahora,
        estado__in=[Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO],
    ).count()
    total_historial = reservaciones.filter(
        Q(estado=Reservacion.Estado.COMPLETADO)
        | Q(estado__in=[Reservacion.Estado.CANCELADO, Reservacion.Estado.RECHAZADO])
    ).count()
    if filtro == "proximas":
        reservaciones = reservaciones.filter(
            fin_reserva__gte=ahora,
            estado__in=[Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO],
        )
    elif filtro == "historial":
        reservaciones = reservaciones.filter(
            Q(estado=Reservacion.Estado.COMPLETADO)
            | Q(estado__in=[Reservacion.Estado.CANCELADO, Reservacion.Estado.RECHAZADO])
        )
    else:
        filtro = "proximas"
        reservaciones = reservaciones.filter(
            fin_reserva__gte=ahora,
            estado__in=[Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO],
        )

    hoy_local = timezone.localdate()
    total_hoy = reservaciones.filter(fecha_reserva__date=hoy_local).count() if filtro == "proximas" else 0
    orden_reservas = ("fecha_reserva", "id") if filtro == "proximas" else ("-fecha_reserva", "-id")
    paginacion = paginar(request, reservaciones.order_by(*orden_reservas))
    reservaciones = paginacion["page_obj"]
    for reservacion in reservaciones.object_list:
        reservacion.puede_cancelar = (
            (puede_gestionar or reservacion.usuario_id == usuario_actual.id)
            and reservacion.estado in [Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO]
            and reservacion.fin_reserva is not None
            and reservacion.fin_reserva > ahora
        )
        reservacion.puede_editar = (
            reservacion.puede_cancelar
            and reservacion.tipo_reserva == Reservacion.Tipo.AREA_COMUN
        )
        reservacion.es_mia = reservacion.usuario_id == usuario_actual.id
        # Datos de presentación: día local para agrupar y duración legible
        inicio_local = timezone.localtime(reservacion.fecha_reserva)
        reservacion.dia = inicio_local.date()
        reservacion.dia_relativo = {0: "Hoy", 1: "Mañana", -1: "Ayer"}.get((reservacion.dia - hoy_local).days, "")
        reservacion.duracion_texto = ""
        if reservacion.fin_reserva:
            minutos = int((reservacion.fin_reserva - reservacion.fecha_reserva).total_seconds() // 60)
            horas, resto = divmod(minutos, 60)
            reservacion.duracion_texto = (f"{horas} h" if horas else "") + (f" {resto} min" if resto else "")
            reservacion.duracion_texto = reservacion.duracion_texto.strip()

    return render(
        request,
        "core/reservaciones/lista.html",
        {
            "usuario_actual": usuario_actual,
            "reservaciones": reservaciones,
            "filtro": filtro,
            "ahora": ahora,
            "total_proximas": total_proximas,
            "total_historial": total_historial,
            "total_hoy": total_hoy,
            "puede_crear_reserva": condominios.exists(),
            "hay_filtros": bool(condominio_filtro or area_filtro or estado_filtro or desde or hasta),
            "puede_gestionar_reservas": puede_gestionar,
            "areas_filtro": areas,
            "condominios_filtro": condominios_filtro,
            "condominio_filtro": condominio_filtro,
            "area_filtro": area_filtro,
            "estado_filtro": estado_filtro,
            "estados_reserva": Reservacion.Estado.choices,
            "desde": desde,
            "hasta": hasta,
            **paginacion,
        },
    )


# ============================== CREAR RESERVACIÓN ==============================

def _condominios_para_reservar(usuario, areas, unidades, area_elegida=None):
    """Condominios entre los que se puede elegir al reservar (los que tienen áreas o unidades)
    y cuál aparece elegido: el del área ya elegida, el condominio principal o el primero."""
    ids = set(areas.values_list("condominio_id", flat=True)) | set(
        unidades.values_list("edificio__condominio_id", flat=True)
    )
    condominios = list(Condominio.objects.filter(pk__in=ids).order_by("nombre"))
    inicial = None
    if area_elegida and str(area_elegida).isdigit():
        inicial = areas.filter(pk=int(area_elegida)).values_list("condominio_id", flat=True).first()
    if inicial is None and usuario.condominio_id in ids:
        inicial = usuario.condominio_id
    if inicial is None and condominios:
        inicial = condominios[0].pk
    return {"condominios_reserva": condominios, "condominio_inicial": inicial}


@login_required
@transaction.atomic
def reservacion_crear(request):
    """
    Permite crear una reserva para un área común.

    Se validan:
    - Que el área permita reservas.
    - Que el usuario pertenezca al condominio.
    - Que exista una unidad válida.
    - Que la fecha no esté en el pasado.
    - Que se respete la anticipación máxima.
    - Que la duración máxima no sea superada.
    - Que la reserva esté completamente dentro
      del horario configurado para el área.
    - Que no exista otra reserva que se cruce.
    """

    usuario_actual = obtener_usuario(request)

    if not usuario_actual.condominios_asignados().exists():
        return redirect("inicio")

    condominios = usuario_actual.condominios_asignados()

    # ============================== ÁREAS DISPONIBLES ==============================

    areas = AreaComun.objects.filter(
        condominio__in=condominios,
        reservable=True,
        activo=True,
    ).prefetch_related(
        "horarios"
    ).order_by(
        "nombre"
    )

    # ============================== UNIDADES DISPONIBLES ==============================

    if es_residente(usuario_actual):

        unidades = Unidad.objects.filter(
            edificio__condominio__in=condominios
        ).filter(
            dueno=usuario_actual
        ) | Unidad.objects.filter(
            edificio__condominio__in=condominios,
            arrendatario=usuario_actual
        )

        unidades = unidades.select_related(
            "edificio"
        ).distinct().order_by(
            "edificio__nombre",
            "piso",
            "posicion"
        )

    else:

        unidades = Unidad.objects.filter(
            edificio__condominio__in=condominios
        ).select_related(
            "edificio"
        ).order_by(
            "edificio__nombre",
            "piso",
            "posicion"
        )

    unidades = unidades.filter(activo=True, edificio__activo=True).select_related(
        "edificio__condominio"
    ).order_by("edificio__condominio__nombre", "edificio__nombre", "piso", "posicion")

    if request.method == "POST":

        area_id = request.POST.get(
            "area_comun",
            ""
        ).strip()

        unidad_id = request.POST.get(
            "unidad",
            ""
        ).strip()

        fecha_reserva_texto = request.POST.get(
            "fecha_reserva",
            ""
        ).strip()

        fin_reserva_texto = request.POST.get(
            "fin_reserva",
            ""
        ).strip()

        notas = request.POST.get(
            "notas",
            ""
        ).strip()

        errores = []
        cantidad_personas_texto = request.POST.get("cantidad_personas", "1").strip()
        try:
            cantidad_personas = int(cantidad_personas_texto)
            if cantidad_personas < 1:
                errores.append("La cantidad de personas debe ser al menos 1.")
                cantidad_personas = 1
        except (TypeError, ValueError):
            cantidad_personas = 1
            errores.append("Indica una cantidad válida de personas.")

        # ============================== ÁREA ==============================

        area = None

        if not area_id:

            errores.append(
                "Debes seleccionar un área común."
            )

        else:

            try:
                area = AreaComun.objects.select_for_update().get(
                    id=int(area_id),
                    condominio__in=condominios
                )

            except (
                AreaComun.DoesNotExist,
                ValueError
            ):
                errores.append(
                    "El área común seleccionada no es válida."
                )

        if area and not area.activo:
            errores.append(
                "El área común seleccionada está desactivada y no admite nuevas reservas."
            )
        elif area and not area.reservable:

            errores.append(
                "El área común seleccionada no permite reservas."
            )

        # ============================== UNIDAD ==============================

        unidad = None

        if not unidad_id:

            errores.append(
                "Debes seleccionar una unidad."
            )

        else:

            try:
                unidad = Unidad.objects.select_related(
                    "edificio"
                ).get(
                    id=int(unidad_id),
                    activo=True,
                    edificio__activo=True,
                    edificio__condominio__in=condominios
                )

            except (
                Unidad.DoesNotExist,
                ValueError
            ):
                errores.append(
                    "La unidad seleccionada no es válida."
                )

        if (
            unidad
            and es_residente(usuario_actual)
            and unidad.dueno_id != usuario_actual.id
            and unidad.arrendatario_id != usuario_actual.id
        ):
            errores.append(
                "Solo puedes realizar reservas usando una unidad de la que seas propietario o arrendatario."
            )

        if (
            area
            and unidad
            and es_residente(usuario_actual)
            and area.requiere_gastos_al_dia
        ):
            from gastos_comunes.services import saldos_acumulados

            saldo_unidad = saldos_acumulados(
                unidad.edificio.condominio
            ).get(unidad.id, 0)
            if saldo_unidad > 0:
                errores.append(
                    "No se puede reservar esta área común porque la unidad tiene gastos comunes impagos. "
                    "Regulariza el saldo pendiente y vuelve a intentarlo."
                )

        if area and unidad and area.condominio_id != unidad.edificio.condominio_id:
            errores.append("El área y la unidad deben pertenecer al mismo condominio.")
        if area and area.capacidad and cantidad_personas > area.capacidad:
            errores.append(f"El área admite hasta {area.capacidad} personas por reserva.")

        # ============================== FECHAS ==============================

        fecha_reserva = None
        fin_reserva = None

        if not fecha_reserva_texto:

            errores.append(
                "Debes indicar la fecha y hora de inicio."
            )

        else:

            try:
                fecha_reserva = datetime.fromisoformat(
                    fecha_reserva_texto
                )

                if timezone.is_naive(fecha_reserva):
                    fecha_reserva = timezone.make_aware(
                        fecha_reserva
                    )

            except ValueError:

                errores.append(
                    "La fecha y hora de inicio no son válidas."
                )

        if not fin_reserva_texto:

            errores.append(
                "Debes indicar la fecha y hora de término."
            )

        else:

            try:
                fin_reserva = datetime.fromisoformat(
                    fin_reserva_texto
                )

                if timezone.is_naive(fin_reserva):
                    fin_reserva = timezone.make_aware(
                        fin_reserva
                    )

            except ValueError:

                errores.append(
                    "La fecha y hora de término no son válidas."
                )

        # ============================== VALIDAR ORDEN ==============================

        if fecha_reserva and fin_reserva:

            if fin_reserva <= fecha_reserva:

                errores.append(
                    "La hora de término debe ser posterior a la hora de inicio."
                )

            if fecha_reserva.date() != fin_reserva.date():

                errores.append(
                    "La reserva debe comenzar y terminar el mismo día."
                )

        # ============================== VALIDAR FECHA ACTUAL ==============================

        ahora = timezone.now()

        if fecha_reserva:

            if fecha_reserva <= ahora:

                errores.append(
                    "La reserva debe comenzar en una fecha y hora futura."
                )

        # ============================== ANTICIPACIÓN MÁXIMA ==============================

        if (
            area
            and fecha_reserva
            and area.dias_anticipacion_maxima is not None
        ):

            dias_anticipacion = (
                fecha_reserva.date() - timezone.localdate(ahora)
            ).days

            if dias_anticipacion > area.dias_anticipacion_maxima:

                errores.append(
                    f"Esta área solo permite reservar con "
                    f"{area.dias_anticipacion_maxima} días de anticipación como máximo."
                )

        # ============================== DURACIÓN MÁXIMA ==============================

        if (
            area
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
            and area.duracion_maxima is not None
        ):

            duracion = fin_reserva - fecha_reserva

            duracion_maxima = timedelta(
                hours=area.duracion_maxima
            )

            if duracion > duracion_maxima:

                errores.append(
                    f"La duración máxima permitida para esta área es de "
                    f"{area.duracion_maxima} horas."
                )

        if (
            area
            and unidad
            and fecha_reserva
            and not area.permite_multiples_reservas_por_unidad_dia
        ):
            fecha_local = timezone.localtime(fecha_reserva).date()
            reserva_diaria_existente = Reservacion.objects.filter(
                area_comun=area,
                unidad=unidad,
                tipo_reserva=Reservacion.Tipo.AREA_COMUN,
                estado__in=[Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO],
                fecha_reserva__date=fecha_local,
            ).exists()
            if reserva_diaria_existente:
                errores.append(
                    "Esta unidad ya tiene una reserva para esta área en ese día. Solo se permite una por día."
                )

        # ============================== HORARIO DEL ÁREA ==============================

        if (
            area
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
            and fecha_reserva.date() == fin_reserva.date()
        ):

            dia_semana = fecha_reserva.weekday()

            hora_inicio = fecha_reserva.time()
            hora_fin = fin_reserva.time()

            horario_valido = HorarioAreaComun.objects.filter(
                area_comun=area,
                dia_semana=dia_semana,
                hora_inicio__lte=hora_inicio,
                hora_fin__gte=hora_fin
            ).exists()

            if not horario_valido:

                errores.append(
                    "La reserva debe estar completamente dentro del horario configurado para el área común."
                )

        # ============================== RESERVAS QUE SE CRUZAN ==============================

        if (
            area
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
        ):

            reservas_existentes = Reservacion.objects.filter(
                area_comun=area,
                estado__in=[
                    Reservacion.Estado.PENDIENTE,
                    Reservacion.Estado.APROBADO,
                ],
                fecha_reserva__lt=fin_reserva,
                fin_reserva__gt=fecha_reserva,
            )

            if reservas_existentes.exists():

                errores.append(
                    "El horario seleccionado se cruza con otra reserva existente para esta área."
                )

            elif not area.permite_reservas_consecutivas:

                reserva_anterior = Reservacion.objects.filter(
                    area_comun=area,
                    estado__in=[
                        Reservacion.Estado.PENDIENTE,
                        Reservacion.Estado.APROBADO,
                    ],
                    fin_reserva=fecha_reserva,
                ).exists()

                reserva_siguiente = Reservacion.objects.filter(
                    area_comun=area,
                    estado__in=[
                        Reservacion.Estado.PENDIENTE,
                        Reservacion.Estado.APROBADO,
                    ],
                    fecha_reserva=fin_reserva,
                ).exists()

                if reserva_anterior or reserva_siguiente:

                    errores.append(
                        "Esta área no permite reservas consecutivas."
                    )

        # ============================== CREAR RESERVA ==============================

        if not errores:

            reservacion = Reservacion(
                tipo_reserva=Reservacion.Tipo.AREA_COMUN,
                usuario=usuario_actual,
                unidad=unidad,
                fecha_reserva=fecha_reserva,
                fin_reserva=fin_reserva,
                estado=Reservacion.Estado.APROBADO,
                notas=notas,
                area_comun=area,
                cantidad_personas=cantidad_personas,
                nombre_invitado="",
            )

            try:
                reservacion.full_clean()

            except ValidationError as error:

                errores.extend(
                    error.messages
                )

            if not errores:

                reservacion.save()

                return redirect(
                    "reservaciones_lista"
                )

        return render(
            request,
            "core/reservaciones/crear.html",
            {
                "usuario_actual": usuario_actual,
                "condominios": condominios,
                "areas": areas,
                "unidades": unidades,
                "errores": errores,
                "datos": request.POST,
                **_condominios_para_reservar(usuario_actual, areas, unidades, request.POST.get("area_comun")),
            }
        )

    return render(
        request,
        "core/reservaciones/crear.html",
        {
            "usuario_actual": usuario_actual,
            "condominios": condominios,
            "areas": areas,
            "unidades": unidades,
            **_condominios_para_reservar(usuario_actual, areas, unidades, request.GET.get("area")),
        }
    )


# ============================== EDITAR RESERVACIÓN ==============================

@login_required
@transaction.atomic
def reservacion_editar(request, reservacion_id):

    usuario_actual = obtener_usuario(request)

    reservacion = get_object_or_404(
        Reservacion.objects.select_related(
            "area_comun",
            "unidad",
            "unidad__edificio",
        ),
        id=reservacion_id
    )

    # Un residente solamente puede editar
    # sus propias reservas.
    if es_residente(usuario_actual):

        if reservacion.usuario_id != usuario_actual.id:
            return redirect("reservaciones_lista")

    # Por ahora solo permitimos editar reservas
    # de áreas comunes.
    if reservacion.tipo_reserva != Reservacion.Tipo.AREA_COMUN:
        return redirect("reservaciones_lista")

    if reservacion.estado == Reservacion.Estado.CANCELADO:
        return redirect("reservaciones_lista")

    if not reservacion.area_comun:
        return redirect("reservaciones_lista")

    area = reservacion.area_comun
    condominio = area.condominio

    if not usuario_actual.puede_acceder_condominio(condominio.id):
        return redirect("inicio")

    areas = AreaComun.objects.filter(
        condominio=condominio,
        reservable=True,
        activo=True,
    ).prefetch_related(
        "horarios"
    ).order_by(
        "nombre"
    )

    if es_residente(usuario_actual):

        unidades = Unidad.objects.filter(
            edificio__condominio=condominio
        ).filter(
            dueno=usuario_actual
        ) | Unidad.objects.filter(
            edificio__condominio=condominio,
            arrendatario=usuario_actual
        )

        unidades = unidades.select_related(
            "edificio"
        ).distinct().order_by(
            "edificio__nombre",
            "piso",
            "posicion"
        )

    else:

        unidades = Unidad.objects.filter(
            edificio__condominio=condominio
        ).select_related(
            "edificio"
        ).order_by(
            "edificio__nombre",
            "piso",
            "posicion"
        )

    unidades = unidades.filter(activo=True, edificio__activo=True)

    if request.method == "POST":

        area_id = request.POST.get(
            "area_comun",
            ""
        ).strip()

        unidad_id = request.POST.get(
            "unidad",
            ""
        ).strip()

        fecha_reserva_texto = request.POST.get(
            "fecha_reserva",
            ""
        ).strip()

        fin_reserva_texto = request.POST.get(
            "fin_reserva",
            ""
        ).strip()

        notas = request.POST.get(
            "notas",
            ""
        ).strip()

        errores = []
        cantidad_personas_texto = request.POST.get("cantidad_personas", "1").strip()
        try:
            cantidad_personas = int(cantidad_personas_texto)
            if cantidad_personas < 1:
                errores.append("La cantidad de personas debe ser al menos 1.")
                cantidad_personas = 1
        except (TypeError, ValueError):
            cantidad_personas = 1
            errores.append("Indica una cantidad válida de personas.")

        # ============================== ÁREA ==============================

        area_nueva = None

        try:

            area_nueva = AreaComun.objects.select_for_update().get(
                id=int(area_id),
                condominio=condominio,
                reservable=True,
                activo=True,
            )

        except (
            AreaComun.DoesNotExist,
            ValueError
        ):

            errores.append(
                "El área común seleccionada no es válida."
            )

        # ============================== UNIDAD ==============================

        unidad = None

        try:

            unidad = Unidad.objects.select_related(
                "edificio"
            ).get(
                id=int(unidad_id),
                activo=True,
                edificio__activo=True,
                edificio__condominio=condominio
            )

        except (
            Unidad.DoesNotExist,
            ValueError
        ):

            errores.append(
                "La unidad seleccionada no es válida."
            )

        if (
            unidad
            and es_residente(usuario_actual)
            and unidad.dueno_id != usuario_actual.id
            and unidad.arrendatario_id != usuario_actual.id
        ):

            errores.append(
                "Solo puedes realizar reservas usando una unidad de la que seas propietario o arrendatario."
            )

        if (
            area_nueva
            and unidad
            and es_residente(usuario_actual)
            and area_nueva.requiere_gastos_al_dia
        ):
            from gastos_comunes.services import saldos_acumulados

            saldo_unidad = saldos_acumulados(
                unidad.edificio.condominio
            ).get(unidad.id, 0)
            if saldo_unidad > 0:
                errores.append(
                    "No se puede modificar esta reserva porque la unidad tiene gastos comunes impagos. "
                    "Regulariza el saldo pendiente y vuelve a intentarlo."
                )

        if area_nueva and area_nueva.capacidad and cantidad_personas > area_nueva.capacidad:
            errores.append(f"El área admite hasta {area_nueva.capacidad} personas por reserva.")

        # ============================== FECHAS ==============================

        fecha_reserva = None
        fin_reserva = None

        try:

            fecha_reserva = datetime.fromisoformat(
                fecha_reserva_texto
            )

            if timezone.is_naive(fecha_reserva):
                fecha_reserva = timezone.make_aware(
                    fecha_reserva
                )

        except ValueError:

            errores.append(
                "La fecha y hora de inicio no son válidas."
            )

        try:

            fin_reserva = datetime.fromisoformat(
                fin_reserva_texto
            )

            if timezone.is_naive(fin_reserva):
                fin_reserva = timezone.make_aware(
                    fin_reserva
                )

        except ValueError:

            errores.append(
                "La fecha y hora de término no son válidas."
            )

        # ============================== VALIDACIONES ==============================

        if fecha_reserva and fin_reserva:

            if fin_reserva <= fecha_reserva:

                errores.append(
                    "La hora de término debe ser posterior a la hora de inicio."
                )

            if fecha_reserva.date() != fin_reserva.date():

                errores.append(
                    "La reserva debe comenzar y terminar el mismo día."
                )

        ahora = timezone.now()

        if fecha_reserva and fecha_reserva <= ahora:

            errores.append(
                "La reserva debe comenzar en una fecha y hora futura."
            )

        if (
            area_nueva
            and fecha_reserva
            and area_nueva.dias_anticipacion_maxima is not None
        ):

            dias_anticipacion = (
                fecha_reserva.date() - timezone.localdate(ahora)
            ).days

            if dias_anticipacion > area_nueva.dias_anticipacion_maxima:

                errores.append(
                    f"Esta área solo permite reservar con "
                    f"{area_nueva.dias_anticipacion_maxima} días de anticipación como máximo."
                )

        if (
            area_nueva
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
            and area_nueva.duracion_maxima is not None
        ):

            duracion = fin_reserva - fecha_reserva

            if duracion > timedelta(
                hours=area_nueva.duracion_maxima
            ):

                errores.append(
                    f"La duración máxima permitida para esta área es de "
                    f"{area_nueva.duracion_maxima} horas."
                )

        if (
            area_nueva
            and unidad
            and fecha_reserva
            and not area_nueva.permite_multiples_reservas_por_unidad_dia
        ):
            fecha_local = timezone.localtime(fecha_reserva).date()
            reserva_diaria_existente = Reservacion.objects.filter(
                area_comun=area_nueva,
                unidad=unidad,
                tipo_reserva=Reservacion.Tipo.AREA_COMUN,
                estado__in=[Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO],
                fecha_reserva__date=fecha_local,
            ).exclude(id=reservacion.id).exists()
            if reserva_diaria_existente:
                errores.append(
                    "Esta unidad ya tiene otra reserva para esta área en ese día. Solo se permite una por día."
                )

        # ============================== HORARIO ==============================

        if (
            area_nueva
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
            and fecha_reserva.date() == fin_reserva.date()
        ):

            dia_semana = fecha_reserva.weekday()

            horario_valido = HorarioAreaComun.objects.filter(
                area_comun=area_nueva,
                dia_semana=dia_semana,
                hora_inicio__lte=fecha_reserva.time(),
                hora_fin__gte=fin_reserva.time(),
            ).exists()

            if not horario_valido:

                errores.append(
                    "La reserva debe estar completamente dentro del horario configurado para el área común."
                )

        # ============================== CRUCES ==============================

        if (
            area_nueva
            and fecha_reserva
            and fin_reserva
            and fin_reserva > fecha_reserva
        ):

            reservas_existentes = Reservacion.objects.filter(
                area_comun=area_nueva,
                estado__in=[
                    Reservacion.Estado.PENDIENTE,
                    Reservacion.Estado.APROBADO,
                ],
                fecha_reserva__lt=fin_reserva,
                fin_reserva__gt=fecha_reserva,
            ).exclude(
                id=reservacion.id
            )

            if reservas_existentes.exists():

                errores.append(
                    "El horario seleccionado se cruza con otra reserva existente para esta área."
                )

            elif not area_nueva.permite_reservas_consecutivas:

                reserva_anterior = Reservacion.objects.filter(
                    area_comun=area_nueva,
                    estado__in=[
                        Reservacion.Estado.PENDIENTE,
                        Reservacion.Estado.APROBADO,
                    ],
                    fin_reserva=fecha_reserva,
                ).exclude(
                    id=reservacion.id
                ).exists()

                reserva_siguiente = Reservacion.objects.filter(
                    area_comun=area_nueva,
                    estado__in=[
                        Reservacion.Estado.PENDIENTE,
                        Reservacion.Estado.APROBADO,
                    ],
                    fecha_reserva=fin_reserva,
                ).exclude(
                    id=reservacion.id
                ).exists()

                if reserva_anterior or reserva_siguiente:

                    errores.append(
                        "Esta área no permite reservas consecutivas."
                    )

        # ============================== GUARDAR ==============================

        if not errores:

            reservacion.area_comun = area_nueva
            reservacion.unidad = unidad
            reservacion.fecha_reserva = fecha_reserva
            reservacion.fin_reserva = fin_reserva
            reservacion.notas = notas
            reservacion.cantidad_personas = cantidad_personas

            try:

                reservacion.full_clean()

            except ValidationError as error:

                errores.extend(
                    error.messages
                )

            if not errores:

                reservacion.save()

                return redirect(
                    "reservaciones_lista"
                )

        return render(
            request,
            "core/reservaciones/editar.html",
            {
                "usuario_actual": usuario_actual,
                "reservacion": reservacion,
                "areas": areas,
                "unidades": unidades,
                "errores": errores,
                "datos": request.POST,
                "fecha_inicio": request.POST.get("fecha_reserva") or timezone.localtime(reservacion.fecha_reserva).strftime("%Y-%m-%dT%H:%M"),
                "fecha_termino": request.POST.get("fin_reserva") or (timezone.localtime(reservacion.fin_reserva).strftime("%Y-%m-%dT%H:%M") if reservacion.fin_reserva else ""),
                "cantidad_personas_edicion": request.POST.get("cantidad_personas", "1"),
                "notas_edicion": request.POST.get("notas", ""),
            }
        )

    return render(
        request,
        "core/reservaciones/editar.html",
        {
            "usuario_actual": usuario_actual,
            "reservacion": reservacion,
            "areas": areas,
            "unidades": unidades,
            "fecha_inicio": timezone.localtime(reservacion.fecha_reserva).strftime("%Y-%m-%dT%H:%M"),
            "fecha_termino": timezone.localtime(reservacion.fin_reserva).strftime("%Y-%m-%dT%H:%M") if reservacion.fin_reserva else "",
            "cantidad_personas_edicion": reservacion.cantidad_personas,
            "notas_edicion": reservacion.notas,
        }
    )

# ============================== CANCELAR RESERVACIÓN ==============================

@login_required
def reservacion_cancelar(request, reservacion_id):
    if request.method != "POST":
        return redirect("reservaciones_lista")

    usuario_actual = obtener_usuario(request)
    reservacion = get_object_or_404(
        Reservacion.objects.select_related("unidad__edificio"),
        id=reservacion_id
    )
    es_super = es_super_administrador(usuario_actual)
    es_personal = es_super or tiene_rol(usuario_actual, "Administrador", "Gestor")

    if not usuario_actual.puede_acceder_condominio(reservacion.unidad.edificio.condominio_id):
        messages.error(request, "No tienes permiso para modificar esta reserva.")
        return redirect("reservaciones_lista")

    if not es_personal and reservacion.usuario_id != usuario_actual.id:
        messages.error(request, "Solo puedes cancelar tus propias reservas.")
        return redirect("reservaciones_lista")

    motivo_cancelacion = request.POST.get("motivo_cancelacion", "").strip()
    if not motivo_cancelacion:
        messages.error(request, "Indica el motivo de la cancelación para que quede registrado y se notifique al residente.")
        return redirect("reservaciones_lista")

    if reservacion.estado not in [Reservacion.Estado.PENDIENTE, Reservacion.Estado.APROBADO]:
        messages.info(request, "Esta reserva ya no está activa.")
    elif reservacion.fin_reserva and reservacion.fin_reserva <= timezone.now():
        messages.info(request, "Las reservas pasadas se conservan en el historial.")
    else:
        # Se conserva el registro para que siga apareciendo en el historial.
        reservacion.estado = Reservacion.Estado.CANCELADO
        reservacion.motivo_cancelacion = motivo_cancelacion
        reservacion._actor = usuario_actual  # notis: quién canceló (no se avisa a sí mismo)
        reservacion.save(update_fields=["estado", "motivo_cancelacion"])
        messages.success(request, "La reserva se canceló y quedó en el historial.")

    return redirect(
        "reservaciones_lista"
    )


# ============================== PÁGINA PÚBLICA ==============================

def landing(request):
    if setup_disponible():
        return redirect("launch:launch")

    if request.user.is_authenticated:
        return redirect("inicio")

    formulario = FormularioContacto(request.POST or None)
    if request.method == "POST":
        if formulario.is_valid():
            if not getattr(settings, "EMAIL_HOST_USER", "") or not getattr(settings, "EMAIL_HOST_PASSWORD", ""):
                messages.error(
                    request,
                    "El formulario está listo, pero falta configurar el correo saliente del sitio. No se envió la solicitud.",
                )
            else:
                datos = formulario.cleaned_data
                asunto = f"Nueva consulta desde la página: {datos['comunidad']}"
                cuerpo = "\n".join([
                    "Nueva solicitud de información de Comunidad al Día",
                    "",
                    f"Nombre: {datos['nombre']}",
                    f"Correo: {datos['correo']}",
                    f"Teléfono: {datos['telefono']}",
                    f"Rol: {datos['rol']}",
                    f"Comunidad: {datos['comunidad']}",
                    f"Unidades aproximadas: {datos['unidades'] or 'No indicado'}",
                    "",
                    "¿Qué le gustaría mejorar?",
                    datos['mensaje'] or "No indicó detalles adicionales.",
                ])
                try:
                    correo = EmailMessage(
                        subject=asunto,
                        body=cuerpo,
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        to=[settings.CONTACT_EMAIL],
                        reply_to=[datos["correo"]],
                    )
                    if correo.send(fail_silently=False) != 1:
                        raise RuntimeError("El backend de correo no confirmó el envío.")
                except Exception:
                    logger.exception("No se pudo enviar la consulta del formulario de contacto")
                    messages.error(
                        request,
                        "No pudimos enviar tu solicitud en este momento. Revisa los datos e inténtalo más tarde.",
                    )
                else:
                    messages.success(
                        request,
                        "Tu solicitud fue enviada. Nos pondremos en contacto contigo pronto.",
                    )
                    return redirect(f"{reverse('landing')}#contacto")

    return render(request, "core/landing.html", {"formulario_contacto": formulario})


@login_required
def condominio_cambiar_estado(request, condominio_id):
    usuario = obtener_usuario(request)
    if request.method != "POST" or not puede_crear_o_desactivar_condominio(usuario):
        if request.method == "POST":
            messages.error(request, "Solo el Super Administrador puede desactivar o reactivar condominios.")
        return redirect("condominios_lista")
    condominio = get_object_or_404(Condominio, pk=condominio_id)
    if not usuario.puede_acceder_condominio(condominio.pk):
        return redirect("condominios_lista")
    condominio.activo = not condominio.activo
    condominio.save(update_fields=["activo"])
    messages.success(
        request,
        f"Condominio {'reactivado' if condominio.activo else 'desactivado'}. Sus datos e historial se conservaron.",
    )
    return redirect("condominios_lista")


@login_required
def edificio_cambiar_estado(request, edificio_id):
    usuario = obtener_usuario(request)
    if request.method != "POST" or not puede_gestionar_condominio(usuario):
        return redirect("inicio")
    edificio = get_object_or_404(Edificio.objects.select_related("condominio"), pk=edificio_id)
    if not usuario.puede_acceder_condominio(edificio.condominio_id):
        return redirect("condominios_lista")
    if edificio.activo:
        n = edificio.desactivar()
        messages.success(request, f"Edificio desactivado junto con {n} unidad{'es' if n != 1 else ''}.")
    else:
        n = edificio.reactivar()
        messages.success(request, f"Edificio reactivado junto con {n} unidad{'es' if n != 1 else ''}.")
    if request.POST.get("volver_a_configuracion") == "1":
        return redirect("edificio_editar", edificio_id=edificio.pk)
    return redirect("edificios_lista", condominio_id=edificio.condominio_id)


@login_required
def unidad_cambiar_estado(request, unidad_id):
    usuario = obtener_usuario(request)
    if request.method != "POST" or not puede_gestionar_condominio(usuario):
        return redirect("inicio")
    unidad = get_object_or_404(Unidad.objects.select_related("edificio__condominio"), pk=unidad_id)
    if not usuario.puede_acceder_condominio(unidad.edificio.condominio_id):
        return redirect("condominios_lista")
    if not unidad.activo:
        edificio = unidad.edificio
        if not edificio.activo:
            messages.error(request, "Primero reactiva el edificio para poder activar sus unidades.")
            return redirect("unidades_lista", edificio_id=edificio.pk)
        if (
            not edificio.numero_pisos
            or not edificio.viviendas_por_piso
            or unidad.piso > edificio.numero_pisos
            or unidad.posicion > edificio.viviendas_por_piso
        ):
            messages.error(
                request,
                "Esta unidad está fuera de la configuración actual. Aumenta primero los pisos o las viviendas por piso del edificio.",
            )
            return redirect("unidades_lista", edificio_id=edificio.pk)
        capacidad = edificio.numero_pisos * edificio.viviendas_por_piso
        activas = edificio.unidades.filter(activo=True).count()
        if activas >= capacidad:
            messages.error(
                request,
                f"No se puede superar la capacidad configurada de {capacidad} unidades activas. Ajusta primero la configuración del edificio.",
            )
            return redirect("unidades_lista", edificio_id=edificio.pk)
    unidad.activo = not unidad.activo
    unidad.desactivada_por_edificio = False  # un cambio a mano manda sobre el del edificio
    unidad.save(update_fields=["activo", "desactivada_por_edificio"])
    actualizar_alicuotas_iguales(unidad.edificio.condominio)
    programar_recalculo_borradores(unidad.edificio.condominio_id)
    if unidad.activo:
        messages.success(
            request,
            f"Unidad {unidad.numero_unidad} reactivada. Se incluirá en los próximos gastos comunes y en el cálculo de alícuotas.",
        )
    else:
        messages.success(
            request,
            f"Unidad {unidad.numero_unidad} desactivada. Su historial se conservó y ya no recibirá nuevos gastos comunes.",
        )
    return redirect("unidades_lista", edificio_id=unidad.edificio_id)
