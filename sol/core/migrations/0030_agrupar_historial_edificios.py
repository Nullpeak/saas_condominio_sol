from datetime import timedelta

from django.db import migrations, models
import django.db.models.deletion


def agrupar_historial_existente(apps, schema_editor):
    Historial = apps.get_model("core", "HistorialAdministrativo")
    Edificio = apps.get_model("core", "Edificio")
    alias = schema_editor.connection.alias
    padres = Historial.objects.using(alias).filter(
        modelo="Condominio", accion="crear", condominio_id__isnull=False,
    ).order_by("pk")

    for padre in padres.iterator():
        edificios = {
            str(pk): (nombre, numero)
            for pk, nombre, numero in Edificio.objects.using(alias).filter(
                condominio_id=padre.condominio_id,
            ).values_list("pk", "nombre", "numero")
        }
        candidatos = Historial.objects.using(alias).filter(
            actor_id=padre.actor_id,
            condominio_id=padre.condominio_id,
            modelo="Edificio",
            accion="actualizar",
            agrupado_en__isnull=True,
            creado__gte=padre.creado,
            creado__lte=padre.creado + timedelta(seconds=30),
        ).order_by("creado", "pk")

        vinculados = []
        resumen = []
        for evento in candidatos.iterator():
            datos_edificio = edificios.get(evento.objeto_id)
            if datos_edificio is None:
                continue
            nombre, numero = datos_edificio
            detalle = "; ".join(
                f"{cambio.get('campo', 'Dato')}: {cambio.get('despues', '—')}"
                for cambio in (evento.campos or [])
                if isinstance(cambio, dict)
            )
            resumen.append({
                "campo": f"{nombre} (edificio {numero})",
                "antes": "—",
                "despues": detalle or "Configurado",
            })
            evento.agrupado_en_id = padre.pk
            vinculados.append(evento)

        if vinculados:
            padre.campos = [
                *(padre.campos or []),
                {
                    "campo": "Edificios configurados",
                    "antes": "—",
                    "despues": str(len(vinculados)),
                },
                *resumen,
            ]
            padre.save(using=alias, update_fields=["campos"])
            Historial.objects.using(alias).bulk_update(vinculados, ["agrupado_en"])


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0029_alter_condominio_formato_numeracion"),
    ]

    operations = [
        migrations.AddField(
            model_name="historialadministrativo",
            name="agrupado_en",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="eventos_agrupados",
                to="core.historialadministrativo",
            ),
        ),
        migrations.RunPython(agrupar_historial_existente, migrations.RunPython.noop),
    ]
