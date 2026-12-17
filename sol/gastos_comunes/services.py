from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from datetime import timedelta
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum, Q
from django.utils import timezone
from core.models import Unidad
from core.audit import omitir_auditoria_liquidaciones, registrar_resumen_liquidacion
from .models import Periodo, Liquidacion, DetalleCargo, ItemGasto, LecturaMedidor, PagoRegistrado, TasaInteresCorriente

CENTAVO = Decimal("0.01")


def dinero(valor):
    return Decimal(valor).quantize(CENTAVO, rounding=ROUND_HALF_UP)


def pesos_clp(valor):
    """Redondea un importe al peso chileno más cercano, sin usar float."""
    return int(Decimal(str(valor)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def monto_item_gasto_clp(gasto):
    """Valida el monto fuente de una boleta, que en CLP debe ser un peso entero."""
    monto = Decimal(str(gasto.monto))
    if monto < 1 or monto != monto.to_integral_value():
        raise ValidationError(
            f"El gasto '{gasto.concepto}' debe tener un monto de al menos $1 y sin decimales. "
            "Corrígelo antes de calcular el período."
        )
    return int(monto)


def repartir_pesos(total, ponderaciones, semilla=0):
    """Distribuye pesos enteros por mayor residuo y devuelve también los ajustes."""
    total = int(total)
    ponderaciones = {
        unidad_id: Decimal(str(peso))
        for unidad_id, peso in ponderaciones.items()
        if Decimal(str(peso)) > 0
    }
    if total < 0:
        raise ValidationError("No se puede distribuir un monto negativo.")
    if total == 0:
        return {}, {}
    if not ponderaciones:
        raise ValidationError("No hay unidades con una proporción válida para distribuir el monto.")

    ids_ordenados = sorted(ponderaciones)
    suma_ponderaciones = sum(ponderaciones.values(), Decimal("0"))
    asignados = {}
    residuos = {}
    for unidad_id, ponderacion in ponderaciones.items():
        exacto = Decimal(total) * ponderacion / suma_ponderaciones
        base = int(exacto.to_integral_value(rounding=ROUND_FLOOR))
        asignados[unidad_id] = base
        residuos[unidad_id] = exacto - base

    pendientes = total - sum(asignados.values())
    rango = len(ids_ordenados)
    posiciones = {unidad_id: indice for indice, unidad_id in enumerate(ids_ordenados)}
    orden = sorted(
        ids_ordenados,
        key=lambda unidad_id: (
            -residuos[unidad_id],
            (posiciones[unidad_id] - semilla) % rango,
        ),
    )
    ajustes = {}
    for unidad_id in orden[:pendientes]:
        asignados[unidad_id] += 1
        ajustes[unidad_id] = 1

    if sum(asignados.values()) != total:
        raise ValidationError("El reparto no cuadra con el monto original; no se puede publicar.")
    return asignados, ajustes


def saldos_acumulados(condominio, hasta_periodo=None):
    """Saldo acumulado por unidad expresado en pesos enteros (CLP)."""
    qs = Liquidacion.objects.filter(periodo__condominio=condominio, periodo__estado=Periodo.Estado.PUBLICADO)
    if hasta_periodo:
        qs = qs.filter(periodo__anio__lte=hasta_periodo.anio).exclude(
            periodo__anio=hasta_periodo.anio, periodo__mes__gt=hasta_periodo.mes
        ).exclude(periodo__anio__gt=hasta_periodo.anio)
    filas = qs.values("unidad_id").annotate(
        ordinario=Sum("total_ordinario"), reserva=Sum("fondo_reserva"),
        extra=Sum("total_extraordinario"), consumos=Sum("consumos"),
        intereses=Sum("intereses"),
    )
    pagados = dict(PagoRegistrado.objects.filter(liquidacion__in=qs).values("liquidacion__unidad_id").annotate(total=Sum("monto")).values_list("liquidacion__unidad_id", "total"))
    saldos = {}
    for fila in filas:
        saldo = (
            (fila["ordinario"] or 0)
            + (fila["reserva"] or 0)
            + (fila["extra"] or 0)
            + (fila["consumos"] or 0)
            + (fila["intereses"] or 0)
            - pagados.get(fila["unidad_id"], Decimal("0"))
        )
        # Los pagos en CLP se cursan en pesos enteros. Redondear aquí evita
        # mostrar $0 y bloquear una reserva por una diferencia de centavos.
        saldos[fila["unidad_id"]] = Decimal(saldo).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    return saldos


def movimientos_cartola(unidad, hasta_periodo=None):
    """Agrupa cargos por liquidación y distribuye pagos a las deudas más antiguas."""
    liquidaciones = list(
        Liquidacion.objects.filter(
            unidad=unidad,
            periodo__estado=Periodo.Estado.PUBLICADO,
        )
        .select_related("periodo", "periodo__condominio")
        .order_by("periodo__anio", "periodo__mes", "periodo__publicado", "pk")
    )
    if hasta_periodo:
        liquidaciones = [
            l for l in liquidaciones
            if (l.periodo.anio, l.periodo.mes) <= (hasta_periodo.anio, hasta_periodo.mes)
        ]
    if not liquidaciones:
        return {"movimientos": [], "total_cargos": Decimal("0"), "total_pagos": Decimal("0"), "saldo": Decimal("0")}

    cargos = []
    for liquidacion in liquidaciones:
        fecha = (liquidacion.periodo.publicado or liquidacion.periodo.creado).date()
        monto = Decimal(liquidacion.total or 0) - Decimal(liquidacion.saldo_anterior or 0)
        if monto <= 0:
            continue
        cargo = {
            "tipo": "cargo", "fecha": fecha, "orden": 0, "monto": monto,
            "unidad": unidad, "liquidacion": liquidacion,
            "periodo": liquidacion.periodo,
            "vencimiento": liquidacion.periodo.vencimiento,
            "saldo_evento": Decimal("0"), "saldo_pendiente": monto,
            "monto_pagado": Decimal("0"), "abonos": [],
        }
        cargos.append(cargo)

    pagos = list(
        PagoRegistrado.objects.filter(
            liquidacion__in=liquidaciones,
            liquidacion__periodo__estado=Periodo.Estado.PUBLICADO,
        )
        .select_related("liquidacion__periodo", "registrado_por")
        .order_by("fecha", "pk")
    )
    total_pagos = Decimal("0")
    for pago in pagos:
        monto = Decimal(pago.monto)
        total_pagos += monto
        restante = monto
        for cargo in cargos:
            if cargo["fecha"] > pago.fecha or cargo["saldo_pendiente"] <= 0:
                continue
            aplicado = min(cargo["saldo_pendiente"], restante)
            cargo["saldo_pendiente"] -= aplicado
            cargo["monto_pagado"] += aplicado
            cargo["abonos"].append({"pago": pago, "monto": aplicado})
            restante -= aplicado
            if restante <= 0:
                break
    for cargo in cargos:
        cargo["saldo_evento"] = cargo["saldo_pendiente"].quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
        # Los pesos chilenos no tienen centavos: un resto menor a $0,50 (de cálculos con
        # decimales en la liquidación) se muestra como $0 y no debe dejar el cargo "pendiente".
        if cargo["saldo_pendiente"].quantize(Decimal("1"), rounding=ROUND_HALF_UP) <= 0:
            cargo["estado"] = "pagado"
            cargo["estado_texto"] = "Pagado"
        elif cargo["monto_pagado"] > 0:
            cargo["estado"] = "abono"
            cargo["estado_texto"] = "Abono · pendiente"
        elif cargo["vencimiento"] < timezone.localdate():
            cargo["estado"] = "vencido"
            cargo["estado_texto"] = "Vencido"
        else:
            cargo["estado"] = "pendiente"
            cargo["estado_texto"] = "Pendiente"
        cargo["abonos"].sort(key=lambda a: (a["pago"].fecha, a["pago"].pk), reverse=True)
    saldo = sum((c["saldo_pendiente"] for c in cargos), Decimal("0"))
    return {
        "movimientos": list(reversed(cargos)),
        "total_cargos": sum((e["monto"] for e in cargos), Decimal("0")),
        "total_pagos": total_pagos,
        "saldo": saldo.quantize(Decimal("1"), rounding=ROUND_HALF_UP),
    }


def fecha_inicio_mora(periodo):
    """El atraso empieza después del vencimiento y del plazo legal de diez días."""
    fecha_emision = (periodo.publicado or periodo.creado).date()
    vencimiento = max(periodo.vencimiento, fecha_emision + timedelta(days=10))
    return vencimiento + timedelta(days=1)


def _interes_en_intervalo(capital, desde, hasta, condominio):
    """Interés simple diario según tasas CMF vigentes, sobre base anual 360."""
    if capital <= 0 or desde >= hasta:
        return Decimal("0")
    tasas = list(TasaInteresCorriente.objects.filter(
        vigente_desde__lt=hasta,
    ).filter(
        Q(vigente_hasta__isnull=True) | Q(vigente_hasta__gte=desde)
    ).order_by("vigente_desde"))
    acumulado = Decimal("0")
    cursor = desde
    while cursor < hasta:
        tasa = next((fila for fila in tasas if fila.vigente_desde <= cursor and (
            fila.vigente_hasta is None or fila.vigente_hasta >= cursor
        )), None)
        if tasa is None:
            raise ValidationError(
                f"Falta la tasa corriente CMF para el {cursor:%d/%m/%Y}. "
                "Registra el certificado correspondiente antes de calcular."
            )
        fin_tramo = min(hasta, tasa.vigente_hasta + timedelta(days=1)) if tasa.vigente_hasta else hasta
        tasa_anual = tasa.tasa_anual
        if condominio.modalidad_mora == condominio.ModalidadMora.REGLAMENTO_TIPO:
            tasa_anual /= Decimal("2")
        elif condominio.tasa_mora_anual is not None:
            tasa_anual = min(condominio.tasa_mora_anual, tasa_anual / Decimal("2"))
        dias = Decimal((fin_tramo - cursor).days)
        acumulado += capital * tasa_anual / Decimal("100") * dias / Decimal("360")
        cursor = fin_tramo
    return acumulado


def resumen_mora(condominio, hasta_fecha=None):
    """Calcula principal vencido e interés simple devengado por unidad.

    Los pagos reducen primero las obligaciones más antiguas. Los intereses ya
    facturados no se capitalizan ni vuelven a generar interés.
    """
    hasta_fecha = hasta_fecha or timezone.localdate()
    liquidaciones = list(Liquidacion.objects.filter(
        periodo__condominio=condominio,
        periodo__estado=Periodo.Estado.PUBLICADO,
        periodo__publicado__isnull=False,
    ).select_related("periodo", "periodo__condominio").order_by(
        "periodo__publicado", "periodo__anio", "periodo__mes", "id"
    ))
    cargos_por_unidad = {}
    for liquidacion in liquidaciones:
        capital = (
            liquidacion.total_ordinario + liquidacion.fondo_reserva
            + liquidacion.total_extraordinario + liquidacion.consumos
        )
        if capital <= 0:
            continue
        periodo = liquidacion.periodo
        cargos_por_unidad.setdefault(liquidacion.unidad_id, []).append({
            "capital": Decimal(capital),
            "saldo": Decimal(capital),
            "inicio_mora": fecha_inicio_mora(periodo),
            "fecha_emision": periodo.publicado.date(),
            "pagos": [],
            "intereses_facturados": Decimal(liquidacion.intereses or 0),
        })

    pagos = list(PagoRegistrado.objects.filter(
        liquidacion__periodo__condominio=condominio,
        liquidacion__periodo__estado=Periodo.Estado.PUBLICADO,
    ).values_list("liquidacion__unidad_id", "fecha", "monto").order_by("fecha", "id"))
    pagos_por_unidad = {}
    for unidad_id, fecha_pago, monto in pagos:
        pagos_por_unidad.setdefault(unidad_id, []).append((fecha_pago, Decimal(monto)))

    resultados = {}
    for unidad_id, cargos in cargos_por_unidad.items():
        for fecha_pago, monto_pago in pagos_por_unidad.get(unidad_id, []):
            restante = monto_pago
            for cargo in cargos:
                if cargo["fecha_emision"] > fecha_pago or cargo["saldo"] <= 0:
                    continue
                aplicado = min(cargo["saldo"], restante)
                if aplicado:
                    cargo["saldo"] -= aplicado
                    cargo["pagos"].append((fecha_pago, aplicado))
                    restante -= aplicado
                if restante <= 0:
                    break

        principal_vencido = Decimal("0")
        interes_devengado = Decimal("0")
        for cargo in cargos:
            inicio = cargo["inicio_mora"]
            if inicio >= hasta_fecha:
                continue
            saldo_interes = cargo["capital"]
            cursor = inicio
            for fecha_pago, aplicado in cargo["pagos"]:
                if fecha_pago <= inicio:
                    saldo_interes -= aplicado
                    continue
                fecha_corte = min(fecha_pago, hasta_fecha)
                interes_devengado += _interes_en_intervalo(
                    max(saldo_interes, Decimal("0")), cursor, fecha_corte, condominio
                )
                saldo_interes -= aplicado
                cursor = fecha_corte
                if cursor >= hasta_fecha:
                    break
            if cursor < hasta_fecha:
                interes_devengado += _interes_en_intervalo(
                    max(saldo_interes, Decimal("0")), cursor, hasta_fecha, condominio
                )
            principal_vencido += cargo["saldo"]

        ya_facturado = sum((cargo["intereses_facturados"] for cargo in cargos), Decimal("0"))
        resultados[unidad_id] = {
            "principal_vencido": principal_vencido.quantize(Decimal("1"), rounding=ROUND_HALF_UP),
            "interes_devengado": dinero(interes_devengado),
            "interes_por_facturar": dinero(max(interes_devengado - ya_facturado, Decimal("0"))),
        }
    return resultados


def esta_en_mora(saldo, mora):
    """Una unidad está vencida si hoy debe algo cuyo plazo ya pasó.

    Cuenta el capital vencido sin pagar y el interés de mora que todavía no se ha
    cobrado. No basta con ``interes_devengado``: es el interés histórico total y
    sigue siendo mayor que cero aunque la unidad ya lo haya pagado, lo que marcaba
    como vencido cualquier cobro nuevo (aún dentro de plazo) de una unidad que
    alguna vez se atrasó.
    """
    mora = mora or {}
    return saldo > 0 and (
        mora.get("principal_vencido", Decimal("0")) > 0
        or mora.get("interes_por_facturar", Decimal("0")) > 0
    )


@transaction.atomic
def calcular_periodo(periodo: Periodo):
    if periodo.estado != Periodo.Estado.BORRADOR:
        raise ValidationError("Solo se pueden calcular períodos en borrador.")
    unidades = list(Unidad.objects.filter(
        edificio__condominio=periodo.condominio,
        edificio__activo=True,
        activo=True,
    ).select_related("edificio"))
    if not unidades:
        raise ValidationError("El condominio no tiene unidades activas; no hay a quién cobrar este período.")
    total_anterior = periodo.liquidaciones.aggregate(total=Sum("total"))["total"]
    if any(u.alicuota is None for u in unidades):
        raise ValidationError("Faltan alícuotas. Carga el porcentaje oficial de todas las unidades antes de calcular.")
    total_alicuotas = sum((u.alicuota for u in unidades), Decimal("0"))
    if total_alicuotas != Decimal("100"):
        raise ValidationError(f"Las alícuotas suman {total_alicuotas}%; deben sumar exactamente 100%.")

    anteriores = saldos_acumulados(periodo.condominio, hasta_periodo=periodo)
    mora_previa = resumen_mora(periodo.condominio, timezone.localdate())
    if not periodo.gastos.exists() and not periodo.lecturas.exists() and not any(saldo > 0 for saldo in anteriores.values()):
        raise ValidationError("Aún no hay gastos ni consumos para este período. Agrega al menos una boleta compartida o una lectura antes de calcular.")

    liquidaciones = {}
    bases_reserva = {}
    for unidad in unidades:
        with omitir_auditoria_liquidaciones():
            liq, _ = Liquidacion.objects.update_or_create(periodo=periodo, unidad=unidad, defaults={
                "alicuota_usada": unidad.alicuota, "total_ordinario": 0, "fondo_reserva": 0,
                "total_extraordinario": 0, "consumos": 0, "saldo_anterior": anteriores.get(unidad.id, Decimal("0")),
                "intereses": 0, "pagos_periodo": 0, "total": 0,
            })
        liq.detalles.all().delete()
        liquidaciones[unidad.id] = liq
        bases_reserva[unidad.id] = Decimal("0")

    for gasto in periodo.gastos.select_related("edificio", "unidad"):
        if gasto.alcance == ItemGasto.Alcance.UNIDAD:
            # Una unidad desactivada deja de recibir cargos; conserva su historial.
            if gasto.unidad_id not in liquidaciones:
                continue
            monto = monto_item_gasto_clp(gasto)
            asignaciones = [(gasto.unidad, monto, 0)]
        else:
            candidatas = [u for u in unidades if gasto.alcance == ItemGasto.Alcance.CONDOMINIO or u.edificio_id == gasto.edificio_id]
            if not candidatas:
                # No se reparte un gasto de edificio si ese edificio no tiene unidades activas.
                continue
            ponderaciones = {unidad.id: unidad.alicuota for unidad in candidatas}
            if not sum(ponderaciones.values(), Decimal("0")):
                raise ValidationError(f"No hay unidades con alícuota para distribuir: {gasto.concepto}.")
            total_gasto = monto_item_gasto_clp(gasto)
            semilla = periodo.anio * 12 + periodo.mes + gasto.pk
            montos_asignados, ajustes = repartir_pesos(
                total_gasto, ponderaciones, semilla=semilla,
            )
            asignaciones = [
                (unidad, montos_asignados[unidad.id], ajustes.get(unidad.id, 0))
                for unidad in candidatas
            ]
            if sum(monto for _, monto, _ in asignaciones) != total_gasto:
                raise ValidationError(f"El reparto de '{gasto.concepto}' no coincide con el total de la boleta.")

        for unidad, monto_asignado, ajuste_redondeo in asignaciones:
            liq = liquidaciones[unidad.id]
            categoria = "ordinario" if gasto.tipo == ItemGasto.Tipo.ORDINARIO else "extraordinario"
            monto_base = monto_asignado - ajuste_redondeo
            if monto_base:
                DetalleCargo.objects.create(
                    liquidacion=liq, concepto=gasto.concepto,
                    categoria=categoria, monto=monto_base, item_gasto=gasto,
                )
            if ajuste_redondeo:
                DetalleCargo.objects.create(
                    liquidacion=liq,
                    concepto=f"Ajuste de reparto por redondeo · {gasto.concepto}",
                    categoria="redondeo", monto=ajuste_redondeo, item_gasto=gasto,
                )
            if categoria == "ordinario": liq.total_ordinario += monto_asignado
            else: liq.total_extraordinario += monto_asignado
            if categoria == "ordinario" and gasto.alcance != ItemGasto.Alcance.UNIDAD:
                bases_reserva[unidad.id] += monto_asignado

    for lectura in periodo.lecturas.select_related("unidad"):
        if lectura.unidad_id not in liquidaciones:
            continue
        monto = pesos_clp(lectura.monto)
        liq = liquidaciones[lectura.unidad_id]
        liq.consumos += monto
        DetalleCargo.objects.create(liquidacion=liq,
            concepto=f"Consumo de {lectura.get_tipo_display()} ({lectura.consumo} unidades)", categoria="consumo", monto=monto)

    base_total_reserva = sum(bases_reserva.values(), Decimal("0"))
    total_fondo_reserva = pesos_clp(
        base_total_reserva * periodo.recargo_reserva / Decimal("100")
    )
    montos_reserva, ajustes_reserva = repartir_pesos(
        total_fondo_reserva,
        bases_reserva,
        semilla=periodo.anio * 12 + periodo.mes,
    ) if total_fondo_reserva else ({}, {})

    for liq in liquidaciones.values():
        liq.total_ordinario = pesos_clp(liq.total_ordinario)
        liq.total_extraordinario = pesos_clp(liq.total_extraordinario)
        liq.consumos = pesos_clp(liq.consumos)
        liq.fondo_reserva = montos_reserva.get(liq.unidad_id, 0)
        monto_base_reserva = liq.fondo_reserva - ajustes_reserva.get(liq.unidad_id, 0)
        if monto_base_reserva:
            DetalleCargo.objects.create(
                liquidacion=liq,
                concepto=f"Fondo de reserva ({periodo.recargo_reserva}%)",
                categoria="reserva", monto=monto_base_reserva,
            )
        if ajustes_reserva.get(liq.unidad_id):
            DetalleCargo.objects.create(
                liquidacion=liq,
                concepto="Ajuste de reparto por redondeo · Fondo de reserva",
                categoria="redondeo", monto=ajustes_reserva[liq.unidad_id],
            )
        liq.intereses = pesos_clp(
            mora_previa.get(liq.unidad_id, {}).get("interes_por_facturar", Decimal("0"))
        )
        if liq.intereses:
            DetalleCargo.objects.create(
                liquidacion=liq,
                concepto=f"Interés por mora acumulado al {timezone.localdate():%d/%m/%Y}",
                categoria="intereses",
                monto=liq.intereses,
            )
        liq.total = pesos_clp(liq.total_ordinario + liq.fondo_reserva + liq.total_extraordinario + liq.consumos + liq.saldo_anterior + liq.intereses)
        with omitir_auditoria_liquidaciones():
            liq.save()
    total_nuevo = sum((liquidacion.total for liquidacion in liquidaciones.values()), Decimal("0"))
    unidades_ids = [unidad.pk for unidad in unidades]
    liquidaciones_obsoletas = periodo.liquidaciones.exclude(unidad_id__in=unidades_ids)
    if liquidaciones_obsoletas.filter(
        Q(pagos__isnull=False) | Q(pagos_online__isnull=False)
    ).distinct().exists():
        raise ValidationError(
            "Una unidad que dejó de estar activa tiene pagos asociados a este borrador; "
            "no se puede retirar su liquidación automáticamente. Contacta a soporte antes de publicar."
        )
    liquidaciones_obsoletas.delete()
    registrar_resumen_liquidacion(periodo, len(liquidaciones), total_anterior, total_nuevo)
    return len(liquidaciones)


def validar_calculo_actual(periodo: Periodo):
    if not periodo.liquidaciones.exists():
        raise ValidationError("Primero calcula las liquidaciones.")
    unidades_activas = list(Unidad.objects.filter(
        edificio__condominio=periodo.condominio,
        edificio__activo=True,
        activo=True,
    ).values_list("id", "alicuota"))
    if not unidades_activas:
        raise ValidationError("El condominio no tiene unidades activas; no hay a quién cobrar este período.")
    liquidaciones = list(periodo.liquidaciones.select_related("unidad"))
    liqui_por_unidad = {liq.unidad_id: liq for liq in liquidaciones}
    if set(liqui_por_unidad) != {unidad_id for unidad_id, _ in unidades_activas} or any(
        liqui_por_unidad[unidad_id].alicuota_usada != alicuota
        for unidad_id, alicuota in unidades_activas
    ):
        raise ValidationError(
            "Cambió la cantidad de unidades activas o sus alícuotas desde el último cálculo. "
            "Recalcula y revisa los importes antes de publicar."
        )
    gastos_aplicados = set(DetalleCargo.objects.filter(
        liquidacion__periodo=periodo,
        item_gasto__isnull=False,
    ).values_list("item_gasto_id", flat=True).distinct())
    gastos_pendientes = []
    unidades_activas_ids = {unidad_id for unidad_id, _ in unidades_activas}
    for gasto in periodo.gastos.select_related("unidad", "edificio"):
        if gasto.alcance == ItemGasto.Alcance.UNIDAD:
            tiene_destinatarios = gasto.unidad_id in unidades_activas_ids
        elif gasto.alcance == ItemGasto.Alcance.EDIFICIO:
            tiene_destinatarios = Unidad.objects.filter(
                edificio_id=gasto.edificio_id, edificio__activo=True, activo=True,
            ).exists()
        else:
            tiene_destinatarios = True
        if tiene_destinatarios and gasto.pk not in gastos_aplicados:
            gastos_pendientes.append(gasto.concepto)
    lecturas_activas = periodo.lecturas.filter(unidad_id__in=unidades_activas_ids).count()
    lecturas_calculadas = DetalleCargo.objects.filter(
        liquidacion__periodo=periodo,
        categoria="consumo",
    ).count()
    if gastos_pendientes or lecturas_activas != lecturas_calculadas:
        raise ValidationError(
            "Agregaste o cambiaste gastos o lecturas después del último cálculo. "
            "Recalcula y revisa los importes antes de publicar."
        )


@transaction.atomic
def publicar_periodo(periodo: Periodo):
    if periodo.estado != Periodo.Estado.BORRADOR:
        raise ValidationError("El período ya fue publicado.")
    validar_calculo_actual(periodo)
    periodo.estado = Periodo.Estado.PUBLICADO
    periodo.publicado = timezone.now()
    periodo.save(update_fields=["estado", "publicado"])
