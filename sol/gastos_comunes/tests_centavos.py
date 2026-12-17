from datetime import date, datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from core.models import Ciudad, Condominio, Unidad, Usuario
from .models import Liquidacion, PagoRegistrado, Periodo
from .services import movimientos_cartola


class CentavosEnCartolaTests(TestCase):
    """Una liquidación con decimales ($104.881,03) pagada en pesos enteros deja un resto
    de centavos que se arrastra a los meses siguientes. Ese resto no debe mostrar "Abono · pendiente"."""

    def test_resto_de_centavos_no_deja_cobro_pendiente(self):
        ciudad = Ciudad.objects.create(nombre="Arica")
        condominio = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad)
        user = get_user_model().objects.create_user(username="adm", password="Clave-segura-123")
        admin = Usuario.objects.create(user=user, condominio=condominio, nombre="A", apellido="B",
                                       email="a@x.cl", rol=Usuario.Rol.ADMINISTRADOR)
        unidad = Unidad.objects.create(edificio=condominio.edificios_set.first(), piso=1, posicion=1, numero_unidad="6-23")

        def liquidacion(mes, monto):
            periodo = Periodo.objects.create(
                condominio=condominio, anio=2026, mes=mes, vencimiento=date(2026, mes, 10),
                estado=Periodo.Estado.PUBLICADO, creado_por=admin,
                publicado=timezone.make_aware(datetime(2026, mes, 2)),
            )
            return Liquidacion.objects.create(periodo=periodo, unidad=unidad, alicuota_usada=Decimal("1"),
                                              total_ordinario=monto, total=monto)

        noviembre = liquidacion(11, Decimal("104881.03"))
        diciembre = liquidacion(12, Decimal("5000"))
        PagoRegistrado.objects.create(liquidacion=noviembre, monto=Decimal("104881"), fecha=date(2026, 11, 15), registrado_por=admin)
        PagoRegistrado.objects.create(liquidacion=diciembre, monto=Decimal("5000"), fecha=date(2026, 12, 5), registrado_por=admin)

        estados = {m["periodo"].mes: m["estado"] for m in movimientos_cartola(unidad)["movimientos"]}
        self.assertEqual(estados, {11: "pagado", 12: "pagado"})

    def test_un_peso_o_mas_sigue_pendiente(self):
        ciudad = Ciudad.objects.create(nombre="Arica")
        condominio = Condominio.objects.create(nombre="Sol", direccion="x", ciudad=ciudad)
        user = get_user_model().objects.create_user(username="adm", password="Clave-segura-123")
        admin = Usuario.objects.create(user=user, condominio=condominio, nombre="A", apellido="B",
                                       email="a@x.cl", rol=Usuario.Rol.ADMINISTRADOR)
        unidad = Unidad.objects.create(edificio=condominio.edificios_set.first(), piso=1, posicion=1, numero_unidad="6-23")
        periodo = Periodo.objects.create(condominio=condominio, anio=2026, mes=11, vencimiento=date(2099, 11, 10),
                                         estado=Periodo.Estado.PUBLICADO, creado_por=admin,
                                         publicado=timezone.make_aware(datetime(2026, 11, 2)))
        liq = Liquidacion.objects.create(periodo=periodo, unidad=unidad, alicuota_usada=Decimal("1"),
                                         total_ordinario=Decimal("5000"), total=Decimal("5000"))
        PagoRegistrado.objects.create(liquidacion=liq, monto=Decimal("4999"), fecha=date(2026, 11, 5), registrado_por=admin)
        self.assertEqual(movimientos_cartola(unidad)["movimientos"][0]["estado"], "abono")
