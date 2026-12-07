from django import forms
from core.models import Condominio, Edificio, Unidad
from .models import Periodo, ItemGasto, PagoRegistrado


class PeriodoForm(forms.ModelForm):
    class Meta:
        model = Periodo
        fields = ["condominio", "anio", "mes", "vencimiento", "recargo_reserva"]
        widgets = {"vencimiento": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, condominios=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["condominio"].widget.attrs["class"] = "form-select"
        self.fields["anio"] = forms.TypedChoiceField(
            label="Año",
            choices=[("", "Seleccionar")] + [(year, str(year)) for year in range(2000, 2101)],
            coerce=int,
            empty_value=None,
            widget=forms.Select(attrs={"class": "form-select"}),
        )
        self.fields["mes"].label = "Mes"
        self.fields["mes"].help_text = ""
        self.fields["mes"].widget = forms.Select(choices=[
            ("", "Seleccionar"),
            (1, "Enero"), (2, "Febrero"), (3, "Marzo"), (4, "Abril"),
            (5, "Mayo"), (6, "Junio"), (7, "Julio"), (8, "Agosto"),
            (9, "Septiembre"), (10, "Octubre"), (11, "Noviembre"), (12, "Diciembre"),
        ], attrs={"class": "form-select"})
        self.fields["vencimiento"].label = "Fecha de vencimiento"
        self.fields["vencimiento"].help_text = "Último día para pagar antes de marcar saldo como vencido."
        self.fields["vencimiento"].widget.attrs["class"] = "form-control"
        self.fields["recargo_reserva"].label = "Fondo de reserva (%)"
        self.fields["recargo_reserva"].help_text = "Porcentaje aplicado a la parte de los gastos ordinarios compartidos; mínimo 5%."
        self.fields["recargo_reserva"].widget.attrs.update({"class": "form-control", "min": "5", "step": "0.01"})
        self.order_fields(["condominio", "mes", "anio", "vencimiento", "recargo_reserva"])
        if condominios is not None:
            self.fields["condominio"].queryset = condominios


class ItemGastoForm(forms.ModelForm):
    class Meta:
        model = ItemGasto
        fields = ["concepto", "tipo", "alcance", "edificio", "unidad", "monto", "respaldo"]
        widgets = {
            "concepto": forms.TextInput(attrs={"class": "form-control", "placeholder": "Ej.: mantención del ascensor"}),
            "tipo": forms.Select(attrs={"class": "form-select"}),
            "alcance": forms.Select(attrs={"class": "form-select"}),
            "edificio": forms.Select(attrs={"class": "form-select"}),
            "unidad": forms.Select(attrs={"class": "form-select"}),
            "monto": forms.NumberInput(attrs={"class": "form-control", "min": "1", "step": "1", "placeholder": "Monto total de la factura"}),
            "respaldo": forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".pdf,.jpg,.jpeg,.png"}),
        }

    def __init__(self, *args, periodo=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["concepto"].label = "Concepto del gasto"
        self.fields["concepto"].help_text = "Qué servicio o trabajo se pagó."
        self.fields["tipo"].label = "Clasificación"
        self.fields["tipo"].help_text = "Habitual o extraordinario aprobado."
        self.fields["alcance"].label = "¿A quién corresponde este gasto?"
        self.fields["alcance"].help_text = "Quién comparte el gasto."
        self.fields["edificio"].label = "Edificio"
        self.fields["edificio"].help_text = "Se reparte entre las unidades del edificio."
        self.fields["unidad"].label = "Unidad"
        self.fields["unidad"].help_text = "Se carga solo a esta unidad."
        self.fields["monto"].label = "Monto total de la boleta o factura ($)"
        self.fields["monto"].help_text = "Ingresa el total exacto en pesos, sin puntos de miles. El sistema calcula la parte que corresponde a cada unidad."
        self.fields["respaldo"].label = "Boleta o factura de respaldo (opcional)"
        self.fields["respaldo"].help_text = "Comprobante opcional."
        if periodo:
            self.fields["edificio"].queryset = Edificio.objects.filter(condominio=periodo.condominio)
            self.fields["unidad"].queryset = Unidad.objects.filter(edificio__condominio=periodo.condominio)

    def clean(self):
        cleaned = super().clean()
        monto = cleaned.get("monto")
        if monto is not None and monto != monto.to_integral_value():
            self.add_error("monto", "Ingresa el monto en pesos enteros; el CLP no se divide en centavos.")
        alcance = cleaned.get("alcance")
        if alcance == ItemGasto.Alcance.CONDOMINIO:
            cleaned["edificio"] = None
            cleaned["unidad"] = None
        elif alcance == ItemGasto.Alcance.EDIFICIO:
            cleaned["unidad"] = None
        elif alcance == ItemGasto.Alcance.UNIDAD:
            cleaned["edificio"] = None
        return cleaned


class PagoForm(forms.ModelForm):
    class Meta:
        model = PagoRegistrado
        fields = ["monto", "fecha", "metodo", "referencia"]
        widgets = {"fecha": forms.DateInput(attrs={"type": "date"})}
