from decimal import Decimal

from django.test import SimpleTestCase

from .services import esta_en_mora


class EstadoMoraTests(SimpleTestCase):
    """Cuándo una unidad se muestra como «Vencido» y cuándo como «Saldo pendiente»."""

    def test_cobro_nuevo_dentro_de_plazo_de_unidad_que_antes_se_atraso(self):
        # Pagó tarde en el pasado (hay interés histórico, ya cobrado) y hoy solo debe
        # un cargo que todavía no vence: no debe aparecer como vencida.
        mora = {"principal_vencido": Decimal("0"), "interes_devengado": Decimal("1227.59"),
                "interes_por_facturar": Decimal("0")}
        self.assertFalse(esta_en_mora(Decimal("5000"), mora))

    def test_capital_vencido_sin_pagar(self):
        mora = {"principal_vencido": Decimal("106023"), "interes_devengado": Decimal("282"),
                "interes_por_facturar": Decimal("0")}
        self.assertTrue(esta_en_mora(Decimal("111250"), mora))

    def test_interes_de_mora_aun_no_cobrado(self):
        mora = {"principal_vencido": Decimal("0"), "interes_devengado": Decimal("500"),
                "interes_por_facturar": Decimal("500")}
        self.assertTrue(esta_en_mora(Decimal("500"), mora))

    def test_sin_saldo_nunca_esta_vencida(self):
        mora = {"principal_vencido": Decimal("100"), "interes_por_facturar": Decimal("10")}
        self.assertFalse(esta_en_mora(Decimal("0"), mora))

    def test_unidad_sin_historial(self):
        self.assertFalse(esta_en_mora(Decimal("5000"), None))
