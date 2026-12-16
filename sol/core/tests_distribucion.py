"""Creación de condominios con distribución: formatos de numeración, pisos con menos
unidades, edificios distintos y subterráneos con estacionamientos."""
import json

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from core import numeracion
from core.models import Ciudad, Condominio, Edificio, EspacioEstacionamiento, Unidad, Usuario
from launch.forms import CondominioForm


def numeros(edificio):
    return sorted(edificio.unidades.values_list("numero_unidad", flat=True))


class NumeracionTests(TestCase):
    def test_formatos(self):
        self.assertEqual(numeracion.numero_unidad("dos_digitos", 1, 3, 2, 4), "1-302")
        self.assertEqual(numeracion.numero_unidad("compacto", 1, 3, 2, 4), "1-32")
        self.assertEqual(numeracion.numero_unidad("letra", 1, 3, 2, 4), "A-302")
        self.assertEqual(numeracion.numero_unidad("letra_corto", 1, 3, 2, 4), "A-32")
        self.assertEqual(numeracion.numero_unidad("compacto", 2, 3, 2, 12), "2-302")  # 12 viviendas: dos dígitos
        self.assertEqual(numeracion.numero_unidad("dos_digitos", 1, 12, 5, 4), "1-1205")

    def test_letras(self):
        self.assertEqual([numeracion.letra_edificio(n) for n in (1, 2, 26, 27, 28)], ["A", "B", "Z", "AA", "AB"])


class CrearConDistribucionTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user("admin", password="x")
        Ciudad.objects.create(nombre="Santiago")
        base = Condominio.objects.create(nombre="Base", direccion="X", ciudad=Ciudad.objects.get(), edificios=1)
        Usuario.objects.create(user=user, nombre="A", apellido="B", email="a@x.cl",
                               rol=Usuario.Rol.ADMINISTRADOR, condominio=base)
        self.client.force_login(user)

    def crear(self, distribucion=None, **extra):
        datos = {"nombre": "Nuevo", "direccion": "Calle 1", "ciudad": "Santiago",
                 "edificios": "3", "numero_pisos": "3", "viviendas_por_piso": "4",
                 "formato_numeracion": "dos_digitos",
                 "distribucion": json.dumps(distribucion or {})}
        datos.update(extra)
        return self.client.post(reverse("condominio_crear"), datos)

    def test_sin_casos_especiales_crea_todo_igual(self):
        self.crear()
        c = Condominio.objects.get(nombre="Nuevo")
        self.assertEqual(c.formato_numeracion, "dos_digitos")
        self.assertEqual(Unidad.objects.filter(edificio__condominio=c).count(), 3 * 3 * 4)
        self.assertIn("1-302", numeros(c.edificios_set.get(numero=1)))

    def test_pisos_con_menos_unidades_aplica_a_todos(self):
        # Piso 1 sin las posiciones 2 y 3 (aseo y escalera); piso 3 sin la 4.
        self.crear({"omitidas": {"1": [2, 3], "3": [4]}})
        c = Condominio.objects.get(nombre="Nuevo")
        for ed in c.edificios_set.all():
            self.assertEqual(ed.unidades.count(), 12 - 3)
            self.assertEqual(ed.posiciones_omitidas, {"1": [2, 3], "3": [4]})
        nums = numeros(c.edificios_set.get(numero=1))
        self.assertIn("1-101", nums); self.assertIn("1-104", nums)
        self.assertNotIn("1-102", nums); self.assertNotIn("1-304", nums)

    def test_edificio_distinto_y_subterraneo(self):
        self.crear({
            "omitidas": {"1": [2, 3]},
            "edificios": {
                "2": {"distinto": True, "pisos": 5, "viviendas": 2, "omitidas": {"5": [2]}},
                "3": {"subterraneo": True, "estacionamientos": 15},
            },
        }, formato_numeracion="letra")
        c = Condominio.objects.get(nombre="Nuevo")
        e1, e2, e3 = c.edificios_set.order_by("numero")
        self.assertEqual(e1.nombre, "Edificio A")
        self.assertEqual(e1.unidades.count(), 10)                       # usa las omitidas generales
        self.assertEqual((e2.numero_pisos, e2.viviendas_por_piso), (5, 2))
        self.assertEqual(e2.unidades.count(), 9)                        # sus propias omitidas
        self.assertIn("B-501", numeros(e2)); self.assertNotIn("B-502", numeros(e2))
        self.assertTrue(e3.subterraneo); self.assertFalse(e1.subterraneo)
        est = EspacioEstacionamiento.objects.filter(condominio=c)
        self.assertEqual(est.count(), 15)
        self.assertTrue(all(e.unidad_id is None and e.subterraneo and e.edificio_id == e3.pk for e in est))
        self.assertEqual(est.order_by("numero").first().numero, "E-001")

    def test_crea_unidades_con_formato_corto_de_letra(self):
        self.crear({}, edificios=1, formato_numeracion="letra_corto")
        condominio = Condominio.objects.get(nombre="Nuevo")
        self.assertEqual(condominio.formato_numeracion, "letra_corto")
        self.assertIn("A-11", numeros(condominio.edificios_set.get()))

    def test_edificio_sin_unidades_es_error(self):
        r = self.crear({"edificios": {"1": {"distinto": True, "pisos": 2, "viviendas": 1, "omitidas": {"1": [1], "2": [1]}}}})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Condominio.objects.filter(nombre="Nuevo").exists())
        self.assertContains(r, "quedó sin unidades")

    def test_json_invalido_es_error_y_no_crea(self):
        r = self.client.post(reverse("condominio_crear"), {
            "nombre": "Nuevo", "direccion": "Calle 1", "ciudad": "Santiago",
            "edificios": "1", "numero_pisos": "3", "viviendas_por_piso": "4", "distribucion": "{no es json",
        })
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Condominio.objects.filter(nombre="Nuevo").exists())

    def test_omitidas_fuera_de_rango_se_ignoran(self):
        form = CondominioForm({"nombre": "N", "direccion": "D", "ciudad": "Santiago", "edificios": 1,
                               "numero_pisos": 3, "viviendas_por_piso": 4,
                               "distribucion": json.dumps({"omitidas": {"9": [1], "1": [7, 2]}})})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["plan_edificios"][0]["posiciones_omitidas"], {"1": [2]})

    def test_editar_pisos_despues_respeta_omitidas(self):
        self.crear({"omitidas": {"1": [2, 3]}})
        ed = Condominio.objects.get(nombre="Nuevo").edificios_set.get(numero=1)
        anterior = (ed.numero_pisos, ed.viviendas_por_piso)
        ed.numero_pisos = 4
        ed.save()
        ed.sincronizar_unidades(anterior)
        nums = numeros(ed)
        self.assertNotIn("1-102", nums)                                 # la omitida no reaparece
        self.assertIn("1-401", nums)                                    # el piso nuevo sí se crea
        self.assertEqual(ed.unidades.count(), 16 - 2)

    def test_sin_formato_usa_compacto_como_antes(self):
        r = self.client.post(reverse("condominio_crear"), {
            "nombre": "Viejo", "direccion": "Calle 1", "ciudad": "Santiago",
            "edificios": "1", "numero_pisos": "3", "viviendas_por_piso": "4",
        })
        c = Condominio.objects.get(nombre="Viejo")
        self.assertEqual(c.formato_numeracion, "compacto")
        self.assertIn("1-34", numeros(c.edificios_set.get()))


class LaunchConDistribucionTests(TestCase):
    def test_launch_crea_con_distribucion(self):
        try:
            url = reverse("launch:launch")
        except Exception:
            url = reverse("launch")
        r = self.client.post(url, {
            "u-username": "super", "u-email": "s@x.cl", "u-nombre": "Ana", "u-apellido": "Soto",
            "u-rut": "7.654.321-6", "u-telefono": "+56 9 7391 1798",
            "u-password1": "UnaClaveSegura.2026", "u-password2": "UnaClaveSegura.2026",
            "c-nombre": "Sol", "c-direccion": "Calle 1", "c-ciudad": "Arica",
            "c-edificios": "2", "c-numero_pisos": "5", "c-viviendas_por_piso": "4",
            "c-formato_numeracion": "dos_digitos",
            "c-distribucion": json.dumps({"omitidas": {"1": [2, 3]}, "edificios": {"1": {"subterraneo": True, "estacionamientos": 8}}}),
        })
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and [f.errors for f in (r.context["user_form"], r.context["condo_form"])])
        c = Condominio.objects.get()
        self.assertEqual(Unidad.objects.filter(edificio__condominio=c).count(), 2 * (20 - 2))
        self.assertEqual(c.estacionamientos.count(), 8)
        self.assertIn("2-104", numeros(c.edificios_set.get(numero=2)))


class CompactoMasDeNueveTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user("admin", password="x")
        Ciudad.objects.create(nombre="Santiago")
        base = Condominio.objects.create(nombre="Base", direccion="X", ciudad=Ciudad.objects.get(), edificios=1)
        Usuario.objects.create(user=user, nombre="A", apellido="B", email="a@x.cl",
                               rol=Usuario.Rol.ADMINISTRADOR, condominio=base)
        self.client.force_login(user)

    def datos(self, **extra):
        d = {"nombre": "N", "direccion": "D", "ciudad": "Santiago", "edificios": 2,
             "numero_pisos": 12, "viviendas_por_piso": 4}
        d.update(extra)
        return d

    def test_compacto_con_mas_de_9_viviendas_es_error(self):
        form = CondominioForm(self.datos(viviendas_por_piso=11, formato_numeracion="compacto"))
        self.assertFalse(form.is_valid())
        self.assertIn("formato_numeracion", form.errors)

    def test_edificio_distinto_con_mas_de_9_tambien_bloquea(self):
        for formato in numeracion.FORMATOS_CORTOS:
            with self.subTest(formato=formato):
                dist = json.dumps({"edificios": {"2": {"distinto": True, "pisos": 3, "viviendas": 10}}})
                form = CondominioForm(self.datos(formato_numeracion=formato, distribucion=dist))
                self.assertFalse(form.is_valid())
                self.assertIn("formato_numeracion", form.errors)

    def test_compacto_con_9_viviendas_y_12_pisos_es_valido_y_sin_repetidos(self):
        form = CondominioForm(self.datos(viviendas_por_piso=9, formato_numeracion="compacto"))
        self.assertTrue(form.is_valid(), form.errors)
        self.client.post(reverse("condominio_crear"), self.datos(viviendas_por_piso=9, formato_numeracion="compacto"))
        ed = Condominio.objects.get(nombre="N").edificios_set.get(numero=1)
        self.assertEqual(ed.unidades.count(), 12 * 9)
        self.assertIn("1-111", numeros(ed))                             # piso 11, vivienda 1
        self.assertIn("1-19", numeros(ed))                              # piso 1, vivienda 9

    def test_sin_formato_y_mas_de_9_usa_dos_digitos(self):
        form = CondominioForm(self.datos(viviendas_por_piso=12))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["formato_numeracion"], "dos_digitos")

    def test_editar_edificio_compacto_a_mas_de_9_es_error(self):
        self.client.post(reverse("condominio_crear"), self.datos(edificios=1, viviendas_por_piso=4, formato_numeracion="compacto"))
        ed = Condominio.objects.get(nombre="N").edificios_set.get()
        r = self.client.post(reverse("edificio_editar", args=[ed.pk]),
                             {"nombre": ed.nombre, "numero_pisos": "12", "viviendas_por_piso": "11"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "admite hasta 9")
        ed.refresh_from_db()
        self.assertEqual(ed.viviendas_por_piso, 4)


class AgregarEdificiosTests(TestCase):
    """Al subir la cantidad de edificios en Editar condominio, los nuevos se crean configurados."""

    def setUp(self):
        user = get_user_model().objects.create_user("admin", password="x")
        self.ciudad = Ciudad.objects.create(nombre="Santiago")
        base = Condominio.objects.create(nombre="Base", direccion="X", ciudad=self.ciudad, edificios=1)
        Usuario.objects.create(user=user, nombre="A", apellido="B", email="a@x.cl",
                               rol=Usuario.Rol.SUPER, condominio=base)
        self.client.force_login(user)
        self.client.post(reverse("condominio_crear"), {
            "nombre": "Nuevo", "direccion": "Calle 1", "ciudad": "Santiago", "edificios": "2",
            "numero_pisos": "3", "viviendas_por_piso": "4", "formato_numeracion": "dos_digitos",
            "distribucion": json.dumps({"edificios": {"1": {"subterraneo": True, "estacionamientos": 5}}}),
        })
        self.condo = Condominio.objects.get(nombre="Nuevo")

    def editar(self, **extra):
        datos = {"nombre": "Nuevo", "direccion": "Calle 1", "ciudad": str(self.ciudad.pk), "edificios": "2",
                 "activo": "on", "modalidad_mora": "reglamento_tipo"}
        datos.update(extra)
        return self.client.post(reverse("condominio_editar", args=[self.condo.pk]), datos)

    def test_sugiere_la_configuracion_comun(self):
        r = self.client.get(reverse("condominio_editar", args=[self.condo.pk]))
        self.assertEqual((r.context["nuevos_pisos_sugeridos"], r.context["nuevas_viviendas_sugeridas"]), (3, 4))
        self.assertEqual(r.context["siguiente_edificio"], 3)

    def test_agrega_edificios_con_departamentos_y_estacionamientos(self):
        r = self.editar(edificios="4", nuevos_pisos="5", nuevas_viviendas="2", distribucion=json.dumps({
            "omitidas": {"1": [2]}, "edificios": {"4": {"subterraneo": True, "estacionamientos": 3}},
        }))
        self.assertEqual(r.status_code, 302)
        e3, e4 = self.condo.edificios_set.filter(numero__in=[3, 4]).order_by("numero")
        for ed in (e3, e4):
            self.assertEqual((ed.numero_pisos, ed.viviendas_por_piso), (5, 2))
            self.assertEqual(ed.unidades.count(), 5 * 2 - 1)
        self.assertIn("3-101", numeros(e3)); self.assertNotIn("3-102", numeros(e3))
        self.assertTrue(e4.subterraneo)
        nuevos = list(e4.estacionamientos.order_by("numero").values_list("numero", flat=True))
        self.assertEqual(nuevos, ["E-006", "E-007", "E-008"])          # siguen la numeración del condominio
        self.condo.refresh_from_db()
        self.assertEqual(self.condo.edificios, 4)

    def test_sin_pisos_no_crea_nada(self):
        r = self.editar(edificios="3", nuevos_pisos="", nuevas_viviendas="")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Indica cuántos pisos")
        self.assertEqual(self.condo.edificios_set.count(), 2)

    def test_formato_corto_no_admite_mas_de_9(self):
        Condominio.objects.filter(pk=self.condo.pk).update(formato_numeracion="compacto")
        r = self.editar(edificios="3", nuevos_pisos="4", nuevas_viviendas="10")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "numeración corta")
        self.assertEqual(self.condo.edificios_set.count(), 2)

    def test_letra_continua_la_secuencia(self):
        Condominio.objects.filter(pk=self.condo.pk).update(formato_numeracion="letra")
        self.editar(edificios="3", nuevos_pisos="2", nuevas_viviendas="1")
        e3 = self.condo.edificios_set.get(numero=3)
        self.assertEqual(e3.nombre, "Edificio C")
        self.assertEqual(numeros(e3), ["C-101", "C-201"])
