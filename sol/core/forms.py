from django import forms


class FormularioContacto(forms.Form):
    ROLES = [
        ("", "Selecciona una opción"),
        ("Comité de administración", "Comité de administración"),
        ("Administrador/a", "Administrador/a"),
        ("Residente", "Residente"),
        ("Otro", "Otro"),
    ]
    RANGOS_UNIDADES = [
        ("", "Selecciona un rango"),
        ("1–30", "1–30"),
        ("31–80", "31–80"),
        ("81–150", "81–150"),
        ("Más de 150", "Más de 150"),
    ]

    nombre = forms.CharField(
        max_length=120,
        widget=forms.TextInput(attrs={"id": "contact-name", "autocomplete": "name", "placeholder": "Tu nombre"}),
    )
    correo = forms.EmailField(
        max_length=254,
        widget=forms.EmailInput(attrs={"id": "contact-email", "autocomplete": "email", "placeholder": "nombre@correo.cl"}),
    )
    telefono = forms.CharField(
        max_length=40,
        widget=forms.TextInput(attrs={"id": "contact-phone", "type": "tel", "autocomplete": "tel", "placeholder": "+56 9 1234 5678"}),
    )
    rol = forms.ChoiceField(
        choices=ROLES,
        widget=forms.Select(attrs={"id": "contact-role"}),
    )
    comunidad = forms.CharField(
        max_length=150,
        widget=forms.TextInput(attrs={"id": "contact-community", "placeholder": "Nombre del condominio"}),
    )
    unidades = forms.ChoiceField(
        choices=RANGOS_UNIDADES,
        required=False,
        widget=forms.Select(attrs={"id": "contact-units"}),
    )
    mensaje = forms.CharField(
        required=False,
        max_length=3000,
        widget=forms.Textarea(attrs={"id": "contact-message", "placeholder": "Cuéntanos brevemente qué necesita tu comunidad", "rows": 4}),
    )
    autorizacion = forms.BooleanField(required=True)
    sitio_web = forms.CharField(required=False, widget=forms.HiddenInput())

    def clean_sitio_web(self):
        # Campo trampa para bots; el formulario legítimo siempre lo deja vacío.
        valor = self.cleaned_data.get("sitio_web", "")
        if valor:
            raise forms.ValidationError("Solicitud no válida.")
        return valor
