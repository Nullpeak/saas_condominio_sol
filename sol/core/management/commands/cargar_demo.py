"""
Carga datos de demostración realistas en un condominio existente.

    pipenv run python manage.py cargar_demo                 # condominio con id más bajo
    pipenv run python manage.py cargar_demo --condominio 1 --password Demo2026!

Crea residentes (dueños y arrendatarios), alícuotas, estacionamientos, áreas comunes
con horarios, reservas, visitas, tickets, anuncios, mantenciones y cuatro meses de
gastos comunes calculados con los servicios reales de la app (con pagos y morosidad).

No borra nada. Si detecta que la demo ya se cargó, se detiene (usa --forzar para
cargar de todas formas). Para volver atrás, restaura el respaldo de db.sqlite3.
"""
import random
import unicodedata
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from anuncios.models import AnuncioOficial, AnuncioResidente
from core.audit import omitir_auditoria_unidades
from core.models import (
    AreaComun, Condominio, Costo, EspacioEstacionamiento, HorarioAreaComun, Reservacion, Unidad, Usuario,
)
from gastos_comunes.models import (
    ItemGasto, LecturaMedidor, Liquidacion, PagoRegistrado, Periodo, TasaInteresCorriente,
)
from gastos_comunes.services import calcular_periodo, publicar_periodo
from mantenimientos.models import ElementoMantenimiento, RegistroMantenimiento
from notis.models import Notification
from tickets.models import Ticket, TicketComentario, TicketEvento
from visitas.models import Visita

DOMINIO = "demo-gdc.example.com"

NOMBRES_H = ["Juan", "Pedro", "Diego", "Matías", "Sebastián", "Felipe", "Cristián", "Rodrigo", "Gonzalo", "Javier",
             "Nicolás", "Tomás", "Benjamín", "Francisco", "Andrés", "Claudio", "Mauricio", "Patricio", "Ignacio",
             "Vicente", "Joaquín", "Alejandro", "Hernán", "Luis", "Jorge", "Manuel", "Raúl", "Eduardo", "Fernando"]
NOMBRES_M = ["María", "Camila", "Valentina", "Francisca", "Constanza", "Javiera", "Catalina", "Fernanda", "Daniela",
             "Paula", "Carolina", "Andrea", "Claudia", "Macarena", "Isidora", "Antonia", "Sofía", "Josefa", "Paz",
             "Loreto", "Verónica", "Patricia", "Gabriela", "Natalia", "Bárbara", "Trinidad", "Romina", "Pamela"]
APELLIDOS = ["González", "Muñoz", "Rojas", "Díaz", "Pérez", "Soto", "Contreras", "Silva", "Martínez", "Sepúlveda",
             "Morales", "Rodríguez", "López", "Fuentes", "Hernández", "Torres", "Araya", "Flores", "Espinoza",
             "Valenzuela", "Castillo", "Tapia", "Reyes", "Gutiérrez", "Castro", "Pizarro", "Álvarez", "Vásquez",
             "Sánchez", "Fernández", "Ramírez", "Carrasco", "Gómez", "Cortés", "Herrera", "Núñez", "Jara", "Vergara",
             "Rivera", "Figueroa", "Riquelme", "García", "Miranda", "Bravo", "Vera", "Molina", "Vega", "Campos",
             "Sandoval", "Olivares", "Zúñiga", "Orellana", "Salazar", "Gallardo", "Henríquez", "Aguilera", "Toro"]


def ascii_slug(texto):
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower().replace(" ", "")


def rut_valido(cuerpo):
    suma, factor = 0, 2
    for d in reversed(str(cuerpo)):
        suma += int(d) * factor
        factor = 2 if factor == 7 else factor + 1
    dv = 11 - suma % 11
    dv = "0" if dv == 11 else "K" if dv == 10 else str(dv)
    return f"{cuerpo}-{dv}"


class Command(BaseCommand):
    help = "Carga datos de demostración realistas en un condominio existente (no borra nada)."

    def add_arguments(self, parser):
        parser.add_argument("--condominio", type=int, help="id del condominio (por defecto el de id más bajo)")
        parser.add_argument("--password", default="Demo2026!", help="Contraseña de todas las cuentas demo")
        parser.add_argument("--semilla", type=int, default=2026, help="Semilla aleatoria (mismo valor = mismos datos)")
        parser.add_argument("--forzar", action="store_true", help="Cargar aunque ya existan datos demo")

    # ------------------------------------------------------------------ util
    def dt(self, d, h=0, m=0):
        return timezone.make_aware(datetime.combine(d, time(h, m)))

    def handle(self, *args, **opts):
        # Nunca mandar correos reales mientras se generan datos.
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        self.r = random.Random(opts["semilla"])
        qs = Condominio.objects.order_by("id")
        self.condo = qs.filter(pk=opts["condominio"]).first() if opts["condominio"] else qs.first()
        if not self.condo:
            raise CommandError("No existe el condominio indicado.")
        if Usuario.objects.filter(email__endswith="@" + DOMINIO).exists() and not opts["forzar"]:
            raise CommandError("La demo ya está cargada (hay usuarios @%s). Usa --forzar si quieres repetir." % DOMINIO)
        self.hoy = timezone.localdate()
        self.unidades = list(Unidad.objects.filter(edificio__condominio=self.condo, edificio__activo=True, activo=True)
                             .select_related("edificio").order_by("edificio__numero", "piso", "posicion"))
        if not self.unidades:
            raise CommandError("El condominio no tiene unidades activas. Crea edificios y unidades primero.")
        self.admin = (Usuario.objects.filter(rol=Usuario.Rol.ADMINISTRADOR, activo=True)
                      .filter(condominio=self.condo).first()
                      or Usuario.objects.filter(rol__in=[Usuario.Rol.ADMINISTRADOR, Usuario.Rol.SUPER]).first())
        if not self.admin:
            raise CommandError("Se necesita al menos un administrador para firmar los registros.")
        self.notif_desde = Notification.objects.order_by("-id").values_list("id", flat=True).first() or 0
        self.hash_pw = make_password(opts["password"])
        self.ruts, self.usernames = set(Usuario.objects.exclude(rut=None).values_list("rut", flat=True)), set(
            get_user_model().objects.values_list("username", flat=True))

        with transaction.atomic():
            self.paso("Personas y unidades", self.personas)
            self.paso("Alícuotas", self.alicuotas)
            self.paso("Estacionamientos", self.estacionamientos)
            self.paso("Áreas comunes y reservas", self.areas_y_reservas)
            self.paso("Visitas", self.visitas)
            self.paso("Tickets", self.tickets)
            self.paso("Anuncios", self.anuncios)
            self.paso("Mantenciones", self.mantenciones)
        # Los gastos van fuera del bloque grande: cada período se calcula sobre lo ya guardado.
        with transaction.atomic():
            self.paso("Gastos comunes", self.gastos_comunes)
        self.paso("Notificaciones", self.ordenar_notificaciones)
        self.resumen(opts["password"])

    def paso(self, nombre, fn):
        self.stdout.write(f"· {nombre}…", ending="")
        self.stdout.flush()
        detalle = fn()
        self.stdout.write(self.style.SUCCESS(f" listo{f' ({detalle})' if detalle else ''}"))

    # ------------------------------------------------------------- personas
    def nuevo_usuario(self, nombre, apellido, rol, apellido2="", telefono=True):
        User = get_user_model()
        base = ascii_slug(f"{nombre.split()[0]}.{apellido}")
        username, n = base, 1
        while username in self.usernames:
            n += 1
            username = f"{base}{n}"
        self.usernames.add(username)
        while True:
            rut = rut_valido(self.r.randint(7_000_000, 24_999_999))
            from core.validators import formatear_rut
            rut = formatear_rut(rut)
            if rut not in self.ruts:
                self.ruts.add(rut)
                break
        email = f"{username}@{DOMINIO}"
        user = User(username=username, email=email, password=self.hash_pw, is_active=True)
        user.save()
        return Usuario.objects.create(
            user=user, condominio=self.condo, nombre=nombre, apellido=apellido, apellido2=apellido2, rol=rol,
            email=email, rut=rut, activo=True,
            telefono=f"+569{self.r.randint(40000000, 99999999)}" if telefono else "",
        )

    def persona_aleatoria(self, rol=Usuario.Rol.RESIDENTE):
        nombre = self.r.choice(NOMBRES_H if self.r.random() < 0.5 else NOMBRES_M)
        a1, a2 = self.r.sample(APELLIDOS, 2)
        return self.nuevo_usuario(nombre, a1, rol, apellido2=a2, telefono=self.r.random() < 0.9)

    def personas(self):
        r = self.r
        self.gestor = self.nuevo_usuario("Héctor", "Valdebenito", Usuario.Rol.GESTOR, "Ortiz")
        self.gestor2 = self.nuevo_usuario("Marisol", "Cáceres", Usuario.Rol.GESTOR, "Lagos")
        self.staff = [self.admin, self.gestor, self.gestor2]
        self.residentes, self.ocupadas = [], []
        dueños_multi = []
        with omitir_auditoria_unidades():
            for u in self.unidades:
                if u.dueno_id or u.arrendatario_id:
                    self.ocupadas.append(u)
                    continue
                if r.random() < 0.10:  # unidad sin registrar todavía
                    continue
                # Algunos dueños tienen dos departamentos (inversionistas que arriendan)
                if dueños_multi and r.random() < 0.06:
                    dueno = r.choice(dueños_multi)
                    vive = False
                else:
                    dueno = self.persona_aleatoria()
                    self.residentes.append(dueno)
                    vive = r.random() < 0.75
                    if not vive:
                        dueños_multi.append(dueno)
                u.dueno = dueno
                u.propietario_vive = vive
                if not vive and r.random() < 0.85:
                    arr = self.persona_aleatoria()
                    self.residentes.append(arr)
                    u.arrendatario = arr
                u.cantidad_residentes = r.choices([1, 2, 3, 4, 5, 6], [12, 28, 25, 22, 9, 4])[0]
                u.save(update_fields=["dueno", "propietario_vive", "arrendatario", "cantidad_residentes"])
                self.ocupadas.append(u)
        return f"2 gestores, {len(self.residentes)} residentes, {len(self.ocupadas)} unidades ocupadas"

    def vecino(self, unidad):
        return unidad.arrendatario or unidad.dueno

    # ------------------------------------------------------------ alícuotas
    def alicuotas(self):
        sin = [u for u in self.unidades if u.alicuota is None]
        if not sin:
            return "ya estaban cargadas"
        if len(sin) != len(self.unidades):
            return "omitidas: hay alícuotas parciales, revísalas a mano"
        # Departamentos de esquina (posición 1 y última) un poco más grandes.
        pesos = []
        for u in self.unidades:
            max_pos = max(x.posicion for x in self.unidades if x.edificio_id == u.edificio_id and x.piso == u.piso)
            pesos.append(Decimal("1.1") if u.posicion in (1, max_pos) else Decimal("0.9"))
        total = sum(pesos)
        valores = [(p * Decimal(100) / total).quantize(Decimal("0.000001")) for p in pesos]
        valores[-1] += Decimal(100) - sum(valores)
        with omitir_auditoria_unidades():
            for u, v in zip(self.unidades, valores):
                u.alicuota = v
                u.save(update_fields=["alicuota"])
        return f"suman {sum(valores)}%"

    # ------------------------------------------------------- estacionamientos
    def estacionamientos(self):
        if self.condo.estacionamientos.exists():
            return "ya existían"
        n = 0
        for i, u in enumerate([u for u in self.ocupadas if self.r.random() < 0.7], start=1):
            EspacioEstacionamiento.objects.create(
                condominio=self.condo, edificio=u.edificio, numero=f"E-{i:03d}", unidad=u,
                tipo=EspacioEstacionamiento.Tipo.RESIDENTE, subterraneo=i % 3 == 0, ocupado=True)
            n += 1
        for i in range(1, 21):
            EspacioEstacionamiento.objects.create(
                condominio=self.condo, numero=f"V-{i:02d}", tipo=EspacioEstacionamiento.Tipo.VISITA,
                ocupado=i in (2, 5, 7, 11, 16))
        return f"{n} de residentes + 20 de visita"

    # ------------------------------------------------------------ áreas comunes
    def areas_y_reservas(self):
        r, c = self.r, self.condo
        costo_quincho = Costo.objects.create(condominio=c, nombre="Arriendo quincho", monto=15000, frecuente=True)
        costo_sala = Costo.objects.create(condominio=c, nombre="Arriendo sala de eventos", monto=20000, frecuente=True)
        Costo.objects.create(condominio=c, nombre="Tarjeta de acceso adicional", monto=8000)
        Costo.objects.create(condominio=c, nombre="Control remoto portón", monto=12000)
        Costo.objects.create(condominio=c, nombre="Multa por ruidos molestos", monto=25000)
        defs = [
            ("Quincho 1", "Quincho techado con parrilla, mesón y baño. Incluye 6 mesas.", 20, True, True, 5, costo_quincho,
             {d: [(12, 23)] for d in range(7)}),
            ("Quincho 2", "Quincho al aire libre junto a las áreas verdes.", 15, True, True, 5, costo_quincho,
             {d: [(12, 23)] for d in range(7)}),
            ("Sala de eventos", "Sala multiuso con cocina, ideal para cumpleaños y reuniones.", 40, True, True, 6, costo_sala,
             {d: [(10, 23)] for d in range(7)}),
            ("Cancha multiuso", "Cancha de baby fútbol y básquetbol con iluminación.", 12, True, False, 2, None,
             {d: [(9, 22)] for d in range(7)}),
            ("Piscina", "Temporada de diciembre a marzo. Uso con pulsera de residente.", 60, False, False, None, None,
             {d: [(11, 20)] for d in range(1, 7)}),
            ("Gimnasio", "Máquinas cardiovasculares y pesas. Uso por orden de llegada.", 10, False, False, None, None,
             {d: [(6, 23)] for d in range(7)}),
            ("Sala de estudio", "Espacio silencioso con WiFi y enchufes.", 8, False, False, None, None,
             {d: [(8, 22)] for d in range(5)}),
        ]
        self.areas = []
        for nombre, desc, cap, reservable, gastos_al_dia, dur, costo, horarios in defs:
            a = AreaComun.objects.create(
                condominio=c, nombre=nombre, descripcion=desc, capacidad=cap, reservable=reservable,
                requiere_reserva=reservable, requiere_gastos_al_dia=gastos_al_dia, duracion_maxima=dur,
                dias_anticipacion_maxima=30 if reservable else None, costo=costo,
                permite_multiples_reservas_por_unidad_dia=False,
            )
            for d, tramos in horarios.items():
                for hi, hf in tramos:
                    HorarioAreaComun.objects.create(area_comun=a, dia_semana=d, hora_inicio=time(hi), hora_fin=time(hf))
            if reservable:
                self.areas.append(a)

        notas = ["Cumpleaños familiar", "Asado con amigos", "Celebración de fin de año", "Reunión de apoderados",
                 "Almuerzo familiar", "Partido con vecinos", "Bautizo", "Despedida", ""]
        ocupado = set()
        n = 0
        for delta in range(-45, 31):
            dia = self.hoy + timedelta(days=delta)
            cantidad = r.choice([0, 1, 1, 2, 3]) + (2 if dia.weekday() >= 4 else 0)
            for _ in range(cantidad):
                a = r.choice(self.areas)
                inicio_h = r.choice([12, 13, 15, 19]) if a.duracion_maxima >= 5 else r.choice([10, 12, 16, 18, 20])
                if (a.pk, dia, inicio_h) in ocupado:
                    continue
                ocupado.add((a.pk, dia, inicio_h))
                u = r.choice(self.ocupadas)
                dur = min(a.duracion_maxima, r.choice([2, 3, 4, 5]))
                if delta < 0:
                    estado = r.choices([Reservacion.Estado.COMPLETADO, Reservacion.Estado.CANCELADO], [9, 1])[0]
                else:
                    estado = r.choices([Reservacion.Estado.APROBADO, Reservacion.Estado.PENDIENTE,
                                        Reservacion.Estado.CANCELADO], [8, 2, 1])[0]
                res = Reservacion.objects.create(
                    tipo_reserva=Reservacion.Tipo.AREA_COMUN, usuario=self.vecino(u), unidad=u, area_comun=a,
                    fecha_reserva=self.dt(dia, inicio_h), fin_reserva=self.dt(dia, min(inicio_h + dur, 23)),
                    estado=estado, cantidad_personas=r.randint(4, a.capacidad), notas=r.choice(notas),
                    motivo_cancelacion="Cambio de planes" if estado == Reservacion.Estado.CANCELADO else "",
                )
                Reservacion.objects.filter(pk=res.pk).update(
                    fecha=self.dt(dia - timedelta(days=r.randint(2, 15)), r.randint(8, 22), r.randint(0, 59)))
                n += 1
        return f"{len(defs)} áreas, {n} reservas"

    # ---------------------------------------------------------------- visitas
    def visitas(self):
        r = self.r
        motivos = ["Visita familiar", "Entrega de compras", "Técnico de internet", "Reunión de estudio", "Visita",
                   "Gasfíter", "Cumpleaños", "Entrega de mueble", "Clases particulares", "Cuidado de mascota"]
        n = 0
        for delta in range(-20, 8):
            dia = self.hoy + timedelta(days=delta)
            for _ in range(r.randint(3, 9) if delta <= 0 else r.randint(1, 3)):
                u = r.choice(self.ocupadas)
                nombre = f"{r.choice(NOMBRES_H + NOMBRES_M)} {r.choice(APELLIDOS)}"
                patente = ""
                if r.random() < 0.4:
                    letras = "BCDFGHJKLPRSTVWXYZ"
                    patente = "".join(r.choice(letras) for _ in range(4)) + f"{r.randint(10, 99)}"
                llegada = salida = None
                if delta < 0:
                    estado = r.choices([Visita.Estado.FINALIZADA, Visita.Estado.SIN_REGISTRO, Visita.Estado.CANCELADA], [8, 1, 1])[0]
                elif delta == 0:
                    estado = r.choice([Visita.Estado.FINALIZADA, Visita.Estado.PRESENTE, Visita.Estado.PENDIENTE])
                else:
                    estado = Visita.Estado.PENDIENTE
                if estado in (Visita.Estado.FINALIZADA, Visita.Estado.PRESENTE):
                    h = r.randint(9, 19) if delta < 0 else r.randint(8, max(8, timezone.localtime().hour - 1))
                    llegada = self.dt(dia, h, r.randint(0, 59))
                    if estado == Visita.Estado.FINALIZADA:
                        salida = llegada + timedelta(minutes=r.randint(20, 240))
                Visita.objects.create(
                    condominio=self.condo, edificio=u.edificio, unidad=u, registrado_por=r.choice([self.gestor, self.gestor2]),
                    nombre=nombre, fecha_visita=dia, motivo=r.choice(motivos), patente_vehiculo=patente,
                    tiempo_llegada=llegada, tiempo_salida=salida, estado=estado)
                n += 1
        return f"{n} visitas"

    # ---------------------------------------------------------------- tickets
    def tickets(self):
        r = self.r
        T = Ticket
        casos = [
            ("Filtración de agua en el techo del baño", T.Categoria.MANTENCION, T.Prioridad.ALTA, T.Estado.EN_REVISION,
             "Desde ayer cae agua del techo del baño, parece venir del departamento de arriba.",
             ["Enviamos al gasfíter mañana a las 10:00. ¿Habrá alguien en el departamento?", "Sí, estaré todo el día. Gracias."]),
            ("Luminaria apagada en la escalera del piso 3", T.Categoria.MANTENCION, T.Prioridad.MEDIA, T.Estado.RESUELTO,
             "La luz del descanso entre el piso 3 y 4 no funciona hace una semana.",
             ["Se reemplazó el foco por uno LED. Quedó funcionando."]),
            ("Ruidos molestos después de medianoche", T.Categoria.CONVIVENCIA, T.Prioridad.MEDIA, T.Estado.ESPERANDO,
             "Los fines de semana hay música fuerte hasta las 3 AM en el departamento de al lado.",
             ["Conversamos con los residentes. ¿Ha vuelto a ocurrir este fin de semana?"]),
            ("Auto estacionado en mi estacionamiento", T.Categoria.ESTACIONAMIENTO, T.Prioridad.ALTA, T.Estado.CERRADO,
             "Un vehículo gris lleva dos días en mi estacionamiento asignado.",
             ["Ubicamos al dueño, era una visita. Ya liberó el espacio.", "Perfecto, muchas gracias."]),
            ("Contenedores de basura rebalsados", T.Categoria.LIMPIEZA, T.Prioridad.MEDIA, T.Estado.RESUELTO,
             "Los contenedores del edificio están llenos y hay bolsas en el suelo.",
             ["Se coordinó un retiro adicional con la empresa de aseo."]),
            ("Portón vehicular se queda abierto", T.Categoria.SEGURIDAD, T.Prioridad.ALTA, T.Estado.EN_REVISION,
             "El portón no cierra solo después de pasar, queda abierto varios minutos.",
             ["Técnico agendado para el jueves. Mientras tanto el conserje lo cerrará manualmente."]),
            ("Consulta por cobro de gasto común de octubre", T.Categoria.ADMINISTRACION, T.Prioridad.BAJA, T.Estado.RESUELTO,
             "Me aparece un cobro extraordinario que no entiendo, ¿me pueden explicar?",
             ["Corresponde a la pintura de fachada aprobada en asamblea. Le adjuntamos el acta por correo."]),
            ("Máquina trotadora del gimnasio en mal estado", T.Categoria.AREAS_COMUNES, T.Prioridad.BAJA, T.Estado.ABIERTO,
             "La trotadora hace un ruido fuerte y la correa se desliza.", []),
            ("Citófono no suena", T.Categoria.MANTENCION, T.Prioridad.MEDIA, T.Estado.ABIERTO,
             "Conserjería no puede avisarme cuando llegan visitas porque el citófono no suena.", []),
            ("Perro suelto en áreas comunes", T.Categoria.CONVIVENCIA, T.Prioridad.MEDIA, T.Estado.CERRADO,
             "Un perro grande anda sin correa cerca de los juegos infantiles.",
             ["Se recordó el reglamento a todos los residentes mediante anuncio."]),
            ("Piscina con agua turbia", T.Categoria.AREAS_COMUNES, T.Prioridad.ALTA, T.Estado.EN_REVISION,
             "El agua de la piscina está verde, ¿se va a limpiar antes del fin de semana?",
             ["La empresa de mantención viene el viernes a primera hora."]),
            ("Solicitud de copia del reglamento de copropiedad", T.Categoria.ADMINISTRACION, T.Prioridad.BAJA, T.Estado.CERRADO,
             "Necesito el reglamento actualizado para mi arrendatario.", ["Enviado al correo registrado."]),
            ("Humedad en muro del estacionamiento subterráneo", T.Categoria.MANTENCION, T.Prioridad.MEDIA, T.Estado.ABIERTO,
             "Hay una mancha de humedad que crece en el muro junto a los estacionamientos E-030 al E-035.", []),
            ("Ascensor de carga bloqueado con muebles", T.Categoria.OTRO, T.Prioridad.BAJA, T.Estado.RESUELTO,
             "Una mudanza dejó muebles en el pasillo bloqueando el paso.", ["Se habló con el residente y se despejó."]),
            ("Cámara de seguridad del acceso peatonal sin imagen", T.Categoria.SEGURIDAD, T.Prioridad.ALTA, T.Estado.ABIERTO,
             "Desde conserjería se ve la cámara del acceso peatonal en negro.", []),
            ("Riego automático encendido a mediodía", T.Categoria.AREAS_COMUNES, T.Prioridad.BAJA, T.Estado.ESPERANDO,
             "Los aspersores se encienden a las 13:00 con pleno sol, se pierde mucha agua.",
             ["Ajustamos el programador a las 06:00. ¿Nos confirma si sigue ocurriendo?"]),
        ]
        estados_txt = dict(T.Estado.choices)
        for i, (titulo, cat, prio, estado, desc, comentarios) in enumerate(casos):
            u = r.choice(self.ocupadas)
            autor = self.vecino(u)
            creado = self.dt(self.hoy - timedelta(days=r.randint(1, 40)), r.randint(8, 22), r.randint(0, 59))
            asignado = r.choice(self.staff) if estado != T.Estado.ABIERTO else None
            t = T.objects.create(condominio=self.condo, usuario=autor, unidad=u, categoria=cat, titulo=titulo,
                                 descripcion=desc, estado=estado, prioridad=prio, asignado=asignado)
            cursor = creado
            ev = TicketEvento.objects.create(ticket=t, autor=autor, tipo=TicketEvento.Tipo.CREADO)
            TicketEvento.objects.filter(pk=ev.pk).update(creado=cursor)
            if asignado:
                cursor += timedelta(hours=r.randint(1, 20))
                ev = TicketEvento.objects.create(ticket=t, autor=self.admin, tipo=TicketEvento.Tipo.ASIGNADO, nuevo=str(asignado))
                TicketEvento.objects.filter(pk=ev.pk).update(creado=cursor)
            if estado != T.Estado.ABIERTO:
                cursor += timedelta(hours=r.randint(1, 10))
                ev = TicketEvento.objects.create(ticket=t, autor=asignado or self.admin, tipo=TicketEvento.Tipo.ESTADO,
                                                 anterior=estados_txt[T.Estado.ABIERTO], nuevo=estados_txt[estado])
                TicketEvento.objects.filter(pk=ev.pk).update(creado=cursor)
            for j, texto in enumerate(comentarios):
                cursor += timedelta(hours=r.randint(2, 30))
                quien = (asignado or self.admin) if j % 2 == 0 else autor
                com = TicketComentario.objects.create(ticket=t, autor=quien, texto=texto)
                TicketComentario.objects.filter(pk=com.pk).update(creado=cursor)
            if i % 4 == 0 and asignado:
                cursor += timedelta(minutes=30)
                com = TicketComentario.objects.create(ticket=t, autor=asignado, interno=True,
                                                      texto="Nota interna: cotizar con proveedor habitual antes de aprobar.")
                TicketComentario.objects.filter(pk=com.pk).update(creado=cursor)
            ahora = timezone.now()
            cursor = min(cursor, ahora)
            T.objects.filter(pk=t.pk).update(
                creado=creado, actualizado=cursor,
                resuelto=cursor if estado in (T.Estado.RESUELTO, T.Estado.CERRADO) else None,
                cerrado=cursor if estado == T.Estado.CERRADO else None)
        return f"{len(casos)} tickets"

    # ---------------------------------------------------------------- anuncios
    def anuncios(self):
        r, c = self.r, self.condo
        edificios = list(c.edificios_set.filter(activo=True).order_by("numero"))
        oficiales = [
            ("Inicio de temporada de piscina 2026-2027",
             "Les informamos que la piscina abre este sábado. Horario: martes a domingo de 11:00 a 20:00. "
             "Recuerden usar la pulsera de residente y ducharse antes de ingresar. Los lunes queda cerrada por mantención.",
             AnuncioOficial.Estado.PUBLICADO, None, 2),
            ("Corte programado de agua – Edificio 4",
             "El jueves entre 09:00 y 14:00 se suspenderá el suministro de agua en el Edificio 4 por cambio de válvulas. "
             "Sugerimos almacenar agua con anticipación.",
             AnuncioOficial.Estado.PUBLICADO, [4], 4),
            ("Asamblea ordinaria de copropietarios",
             "Se cita a asamblea ordinaria el sábado 13 de diciembre a las 11:00 en la sala de eventos. Tabla: cuenta "
             "anual de la administración, presupuesto 2027 y elección del comité. Se puede participar con poder simple.",
             AnuncioOficial.Estado.PUBLICADO, None, 1),
            ("Fumigación de áreas comunes",
             "El próximo martes se realizará la fumigación y desratización semestral. Mantengan a sus mascotas dentro "
             "de los departamentos entre 10:00 y 13:00.",
             AnuncioOficial.Estado.PUBLICADO, None, 6),
            ("Recordatorio: uso del quincho",
             "Las reservas del quincho son hasta las 23:00 y deben dejarse limpias. El incumplimiento podrá significar "
             "la suspensión de reservas por 30 días según el reglamento interno.",
             AnuncioOficial.Estado.PUBLICADO, None, 12),
            ("Pintura de fachada Edificios 3 y 4",
             "Durante octubre se pintó la fachada de los edificios 3 y 4, según lo aprobado en asamblea extraordinaria. "
             "El costo se reflejó como gasto extraordinario en la liquidación de octubre.",
             AnuncioOficial.Estado.ARCHIVADO, [3, 4], 40),
            ("Nuevo horario de conserjería (borrador)",
             "A partir de enero la conserjería funcionará con turnos rotativos 24/7. Detalles pronto.",
             AnuncioOficial.Estado.BORRADOR, None, 0),
        ]
        for titulo, desc, estado, eds, dias in oficiales:
            a = AnuncioOficial.objects.create(
                condominio=c, autor=self.admin if r.random() < 0.6 else self.gestor, titulo=titulo, descripcion=desc,
                estado=estado, alcance=AnuncioOficial.Alcance.EDIFICIOS if eds else AnuncioOficial.Alcance.TODOS)
            if eds:
                a.edificios.set([e for e in edificios if e.numero in eds])
            AnuncioOficial.objects.filter(pk=a.pk).update(creado=self.dt(self.hoy - timedelta(days=dias), 9, r.randint(0, 59)))
        vecinos = [
            ("Vendo bicicleta aro 26", "Bicicleta montaña en buen estado, poco uso. $85.000 conversables. Escribir al interno.",
             AnuncioResidente.Estado.PUBLICADO, AnuncioResidente.Alcance.CONDOMINIO, 3),
            ("Se busca gato naranjo", "Se perdió nuestro gato \"Michi\" el domingo, es naranjo con collar azul. Cualquier dato se agradece.",
             AnuncioResidente.Estado.PUBLICADO, AnuncioResidente.Alcance.CONDOMINIO, 1),
            ("Clases particulares de matemáticas", "Profesora de matemáticas ofrece clases para básica y media. Primera clase gratis.",
             AnuncioResidente.Estado.PUBLICADO, AnuncioResidente.Alcance.CONDOMINIO, 9),
            ("Busco estacionamiento en arriendo", "Necesito arrendar un estacionamiento cerca del Edificio 2, de preferencia techado.",
             AnuncioResidente.Estado.PUBLICADO, AnuncioResidente.Alcance.EDIFICIO, 5),
            ("Venta de empanadas para Fiestas Patrias", "Empanadas de pino y queso por encargo.",
             AnuncioResidente.Estado.ARCHIVADO, AnuncioResidente.Alcance.CONDOMINIO, 75),
            ("Regalo muebles por cambio de casa", "Regalo sillón de 3 cuerpos y velador. Retirar este fin de semana.",
             AnuncioResidente.Estado.PENDIENTE, AnuncioResidente.Alcance.CONDOMINIO, 0),
            ("Rifa solidaria", "Rifa a beneficio, números a $1.000. Premios donados por vecinos.",
             AnuncioResidente.Estado.PENDIENTE, AnuncioResidente.Alcance.EDIFICIO, 0),
            ("Publicidad de empresa de mudanzas", "Mudanzas baratas, llame ya.",
             AnuncioResidente.Estado.RECHAZADO, AnuncioResidente.Alcance.CONDOMINIO, 6),
        ]
        for titulo, desc, estado, alcance, dias in vecinos:
            u = r.choice(self.ocupadas)
            a = AnuncioResidente.objects.create(condominio=c, autor=self.vecino(u), unidad=u, titulo=titulo,
                                                descripcion=desc, estado=estado, alcance=alcance)
            creado = self.dt(self.hoy - timedelta(days=dias), r.randint(8, 21), r.randint(0, 59))
            moderado = creado + timedelta(hours=r.randint(1, 12)) if estado != AnuncioResidente.Estado.PENDIENTE else None
            AnuncioResidente.objects.filter(pk=a.pk).update(
                creado=creado, moderado=moderado,
                moderado_por=self.admin if moderado else None)
        return f"{len(oficiales)} oficiales, {len(vecinos)} de residentes"

    # ------------------------------------------------------------ mantenciones
    def mantenciones(self):
        r, hoy = self.r, self.hoy
        P, C = RegistroMantenimiento.TipoMantenimiento.PREVENTIVO, RegistroMantenimiento.TipoMantenimiento.CORRECTIVO
        E = RegistroMantenimiento.Estado
        elementos = [
            ("Agua potable", "Sistema de bombas de agua", "Sala de bombas, subterráneo Edificio 1", "Hidrotec SpA", "+56222334455", 90),
            ("Piscina", "Piscina comunitaria", "Área recreativa", "Piscinas del Norte Ltda.", "+56582251100", 30),
            ("Accesos", "Portón vehicular principal", "Acceso calle principal", "Automatismos Arica", "+56582234567", 180),
            ("Electricidad", "Grupo electrógeno", "Sala eléctrica", "Energía Total SpA", "+56226789012", 180),
            ("Seguridad", "Red seca y extintores", "Todos los edificios", "Extintores Andes", "+56582298765", 365),
            ("Seguridad", "Cámaras CCTV", "Conserjería y perímetro", "VisionSeg Chile", "+56229876543", 180),
            ("Áreas verdes", "Riego automático y jardines", "Áreas verdes", "Jardines Azapa", "+56582212121", 30),
            ("Agua potable", "Estanque de agua potable", "Azotea Edificio 5", "Hidrotec SpA", "+56222334455", 180),
        ]
        n = 0
        for cat, nombre, ubic, empresa, fono, freq in elementos:
            el = ElementoMantenimiento.objects.create(
                condominio=self.condo, categoria=cat, nombre=nombre, ubicacion=ubic, empresa_actual=empresa,
                telefono_actual=fono, correo_actual=f"contacto@{ascii_slug(empresa.split()[0])}.example.com",
                creado_por=self.admin)
            fecha = hoy - timedelta(days=min(freq * 3, 300))
            while fecha < hoy:
                prox = fecha + timedelta(days=freq)
                RegistroMantenimiento.objects.create(
                    elemento=el, tipo_mantenimiento=P, fecha=fecha, estado=E.COMPLETADO, empresa=empresa,
                    telefono_empresa=fono, descripcion=f"Mantención preventiva de {nombre.lower()}.",
                    detalle_cierre="Sin observaciones. Equipo operativo.", proximo_mantenimiento=prox, creado_por=self.gestor)
                n += 1
                fecha = prox
            RegistroMantenimiento.objects.create(
                elemento=el, tipo_mantenimiento=P, fecha=fecha, estado=E.PROGRAMADO, empresa=empresa,
                telefono_empresa=fono, descripcion=f"Mantención preventiva programada de {nombre.lower()}.",
                creado_por=self.gestor)
            n += 1
        porton = ElementoMantenimiento.objects.get(condominio=self.condo, nombre="Portón vehicular principal")
        RegistroMantenimiento.objects.create(
            elemento=porton, tipo_mantenimiento=C, fecha=hoy - timedelta(days=1), estado=E.EN_CURSO,
            empresa="Automatismos Arica", descripcion="El portón no cierra automáticamente; revisar fotocelda y tarjeta controladora.",
            creado_por=self.gestor)
        bombas = ElementoMantenimiento.objects.get(condominio=self.condo, nombre="Sistema de bombas de agua")
        RegistroMantenimiento.objects.create(
            elemento=bombas, tipo_mantenimiento=C, fecha=hoy - timedelta(days=52), estado=E.COMPLETADO,
            empresa="Hidrotec SpA", descripcion="Falla de presión en pisos altos.",
            detalle_cierre="Se reemplazó el presostato de la bomba 2.", creado_por=self.gestor)
        return f"{len(elementos)} elementos, {n + 2} registros"

    # --------------------------------------------------------- gastos comunes
    def gastos_comunes(self):
        r, c, hoy = self.r, self.condo, self.hoy
        if c.periodos_gastos.exists():
            return "omitido: el condominio ya tiene períodos"
        if not TasaInteresCorriente.objects.filter(vigente_desde__lte=hoy - timedelta(days=150)).exists() \
                and not TasaInteresCorriente.objects.exists():
            TasaInteresCorriente.objects.create(
                vigente_desde=hoy.replace(day=1) - timedelta(days=200), tasa_anual=Decimal("38.5000"),
                certificado="DEMO – reemplazar por certificado CMF real", fuente_url="https://www.cmfchile.cl/")
        edificios = list(c.edificios_set.filter(activo=True).order_by("numero"))
        # Últimos 4 meses cerrados + el mes en curso en borrador.
        meses = []
        a, m = hoy.year, hoy.month
        for _ in range(5):
            meses.append((a, m))
            a, m = (a - 1, 12) if m == 1 else (a, m - 1)
        meses.reverse()
        lectura = {u.pk: Decimal(r.randint(300, 900)) for u in self.unidades}
        morosas = set(u.pk for u in r.sample(self.unidades, k=max(1, len(self.unidades) // 14)))
        self.morosas = morosas
        n_pagos = 0
        for idx, (anio, mes) in enumerate(meses):
            ultimo = idx == len(meses) - 1
            sig = date(anio + (mes == 12), 1 if mes == 12 else mes + 1, 1)
            periodo = Periodo.objects.create(condominio=c, anio=anio, mes=mes, vencimiento=sig.replace(day=10),
                                             recargo_reserva=Decimal("5"), creado_por=self.admin)
            fluct = lambda base: Decimal(int(base * r.uniform(0.92, 1.08)))
            gastos = [
                ("Remuneraciones personal de conserjería y aseo", 9_850_000),
                ("Leyes sociales e imposiciones", 1_480_000),
                ("Honorarios administración", 1_800_000),
                ("Electricidad áreas comunes", fluct(1_250_000 if mes not in (12, 1, 2) else 1_520_000)),
                ("Agua áreas comunes y riego", fluct(420_000 if mes not in (12, 1, 2) else 690_000)),
                ("Jardinería", 650_000),
                ("Mantención piscina", 280_000 if mes in (11, 12, 1, 2, 3) else 90_000),
                ("Seguro contra incendio", 540_000),
                ("Materiales de aseo", fluct(240_000)),
                ("Mantención portón y CCTV", 185_000),
            ]
            for concepto, monto in gastos:
                ItemGasto.objects.create(periodo=periodo, concepto=concepto, tipo=ItemGasto.Tipo.ORDINARIO, monto=monto)
            for e in edificios:
                ItemGasto.objects.create(periodo=periodo, concepto=f"Aseo y luz de escaleras {e.nombre}",
                                         tipo=ItemGasto.Tipo.ORDINARIO, alcance=ItemGasto.Alcance.EDIFICIO,
                                         edificio=e, monto=fluct(95_000))
            if idx == 2:
                for e in edificios:
                    if e.numero in (3, 4):
                        ItemGasto.objects.create(periodo=periodo, concepto=f"Pintura de fachada {e.nombre}",
                                                 tipo=ItemGasto.Tipo.EXTRAORDINARIO, alcance=ItemGasto.Alcance.EDIFICIO,
                                                 edificio=e, monto=3_400_000)
            if idx == 1:
                ItemGasto.objects.create(periodo=periodo, concepto="Cuota fondo para reparación de bombas",
                                         tipo=ItemGasto.Tipo.EXTRAORDINARIO, monto=2_000_000)
            for u in r.sample(self.ocupadas, k=3):
                ItemGasto.objects.create(periodo=periodo, concepto="Multa por ruidos molestos (reglamento interno)",
                                         tipo=ItemGasto.Tipo.ORDINARIO, alcance=ItemGasto.Alcance.UNIDAD, unidad=u, monto=25_000)
            for u in self.unidades:
                if u.pk not in {x.pk for x in self.ocupadas}:
                    consumo = Decimal(r.randint(0, 2))
                else:
                    consumo = Decimal(r.randint(4, 6) * (u.cantidad_residentes or 2) + r.randint(-3, 4)).max(Decimal(1))
                LecturaMedidor.objects.create(periodo=periodo, unidad=u, tipo=LecturaMedidor.Tipo.AGUA,
                                              lectura_anterior=lectura[u.pk], lectura_actual=lectura[u.pk] + consumo,
                                              tarifa=Decimal("1180.0000"))
                lectura[u.pk] += consumo
            calcular_periodo(periodo)
            if ultimo:
                break  # el mes en curso queda calculado pero en borrador
            publicar_periodo(periodo)
            publicado = timezone.make_aware(datetime.combine(sig + timedelta(days=1), time(10, 0)))
            Periodo.objects.filter(pk=periodo.pk).update(publicado=publicado, creado=publicado - timedelta(days=3))
            periodo.refresh_from_db()
            # Pagos: la mayoría paga a tiempo; algunos pagan tarde, parcial o no pagan.
            reciente = idx == len(meses) - 2
            for liq in Liquidacion.objects.filter(periodo=periodo).select_related("unidad"):
                if liq.total <= 0:
                    continue
                if liq.unidad_id in morosas:
                    if r.random() < 0.85:
                        continue
                    monto = (liq.total * Decimal("0.3")).quantize(Decimal("1"))
                else:
                    p = r.random()
                    if reciente and p < 0.55:
                        continue  # aún no vence el mes actual
                    if p < 0.05:
                        continue
                    monto = liq.total if p > 0.10 else (liq.total * Decimal("0.5")).quantize(Decimal("1"))
                fecha = sig + timedelta(days=r.randint(1, 18))
                if fecha > hoy:
                    fecha = hoy - timedelta(days=r.randint(0, 2))
                metodo = r.choices(["Transferencia", "Webpay", "Efectivo", "Cheque"], [55, 30, 12, 3])[0]
                PagoRegistrado.objects.create(liquidacion=liq, monto=monto, fecha=fecha, metodo=metodo,
                                              referencia=f"{metodo[:3].upper()}-{r.randint(100000, 999999)}",
                                              registrado_por=self.admin)
                n_pagos += 1
        return f"{len(meses)} períodos ({len(meses) - 1} publicados + 1 en borrador), {n_pagos} pagos"

    # ---------------------------------------------------------- notificaciones
    def ordenar_notificaciones(self):
        nuevas = Notification.objects.filter(id__gt=self.notif_desde)
        total = nuevas.count()
        conservar = []
        for recipient in set(nuevas.values_list("recipient_id", flat=True)):
            ids = list(nuevas.filter(recipient_id=recipient).order_by("-id").values_list("id", flat=True)[:8])
            conservar += ids
            Notification.objects.filter(id__in=ids[4:]).update(is_read=True)
        nuevas.exclude(id__in=conservar).delete()
        return f"{len(conservar)} de {total} conservadas (máx. 8 por persona)"

    # ----------------------------------------------------------------- resumen
    def resumen(self, password):
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"Demo cargada en «{self.condo.nombre}». Contraseña de todas las cuentas: {password}"))
        self.stdout.write("Cuentas para probar (puedes entrar con el usuario o con el RUT):")
        filas = [("Gestor", self.gestor, None), ("Gestor", self.gestor2, None)]
        dueno = next(u for u in self.ocupadas if u.dueno and u.propietario_vive and not u.arrendatario)
        arr = next(u for u in self.ocupadas if u.arrendatario)
        moroso = next((u for u in self.ocupadas if u.pk in getattr(self, "morosas", ())), None)
        filas += [("Residente dueño", dueno.dueno, dueno), ("Arrendatario", arr.arrendatario, arr),
                  ("Dueño que arrienda", arr.dueno, arr)]
        if moroso:
            filas.append(("Residente con deuda", self.vecino(moroso), moroso))
        for rol, p, u in filas:
            rut = p.rut or "Sin RUT"
            self.stdout.write(f"  {rol:<20} {p.user.username:<24} RUT {rut:<13} {('unidad ' + u.numero_unidad) if u else ''}")
