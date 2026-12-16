import json

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password

from core.validators import (
    formatear_rut,
    formatear_telefono,
    normalizar_email,
    normalizar_nombre_propio,
    validar_email,
    validar_imagen,
    validar_rut,
    validar_telefono,
)

from core import numeracion

from .ciudades import ciudades_chile

MAX_VIVIENDAS_POR_PISO = 30
MAX_ESTACIONAMIENTOS = 999


class SuperUsuarioForm(forms.Form):
    username = forms.CharField(label="Nombre de usuario", max_length=150)
    nombre = forms.CharField(label="Nombre", max_length=30)
    nombre2 = forms.CharField(label="Segundo nombre (opcional)", max_length=30, required=False)
    apellido = forms.CharField(label="Apellido", max_length=30)
    apellido2 = forms.CharField(label="Segundo apellido (opcional)", max_length=30, required=False)
    email = forms.EmailField(label="Correo electrónico", max_length=50, validators=[validar_email])
    rut = forms.CharField(label="RUT", max_length=12, validators=[validar_rut])
    telefono = forms.CharField(
        label="Teléfono",
        max_length=20,
        validators=[validar_telefono],
        widget=forms.TextInput(
            attrs={"placeholder": "+56 9 1234 5678", "inputmode": "tel", "autocomplete": "tel"}
        ),
    )
    password1 = forms.CharField(label="Contraseña", widget=forms.PasswordInput)
    password2 = forms.CharField(label="Repite la contraseña", widget=forms.PasswordInput)

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if get_user_model().objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("Ese nombre de usuario ya existe.")
        return username

    def clean_email(self):
        return normalizar_email(self.cleaned_data["email"])

    def clean_nombre(self):
        return normalizar_nombre_propio(self.cleaned_data["nombre"])

    def clean_nombre2(self):
        return normalizar_nombre_propio(self.cleaned_data.get("nombre2", ""))

    def clean_apellido(self):
        return normalizar_nombre_propio(self.cleaned_data["apellido"])

    def clean_apellido2(self):
        return normalizar_nombre_propio(self.cleaned_data.get("apellido2", ""))

    def clean_rut(self):
        # Mismo formato con el que Usuario.save() lo guarda: 12345678-5
        return formatear_rut(self.cleaned_data["rut"])

    def clean_telefono(self):
        # Se guarda normalizado: +56912345678
        telefono = formatear_telefono(self.cleaned_data["telefono"])
        if len(telefono) > 15:  # largo máximo de Usuario.telefono
            raise forms.ValidationError("El teléfono es demasiado largo.")
        return telefono

    def clean(self):
        cleaned = super().clean()
        p1, p2 = cleaned.get("password1"), cleaned.get("password2")
        if p1 and p2:
            if p1 != p2:
                self.add_error("password2", "Las contraseñas no coinciden.")
            else:
                try:
                    validate_password(p1)
                except forms.ValidationError as e:
                    self.add_error("password1", e)
        return cleaned


class CondominioForm(forms.Form):
    nombre = forms.CharField(label="Nombre del condominio", max_length=150)
    direccion = forms.CharField(label="Dirección", max_length=255)
    ciudad = forms.CharField(
        label="Ciudad",
        max_length=50,
        widget=forms.TextInput(attrs={"list": "lista-ciudades", "autocomplete": "off"}),
    )
    edificios = forms.IntegerField(label="Cantidad de edificios", min_value=1, initial=1)
    numero_pisos = forms.IntegerField(label="Pisos por edificio", min_value=2, max_value=20)
    viviendas_por_piso = forms.IntegerField(label="Viviendas por piso", min_value=1, max_value=MAX_VIVIENDAS_POR_PISO)
    # Cómo se numeran las unidades. Si no llega (formularios antiguos), se usa el formato compacto.
    formato_numeracion = forms.ChoiceField(
        label="Numeración de las unidades", choices=numeracion.FORMATOS, required=False,
        initial=numeracion.DOS_DIGITOS, widget=forms.RadioSelect,
    )
    # JSON que arma la interfaz (subterráneos, pisos con menos unidades y edificios distintos).
    # Vacío = todos los edificios iguales, como antes. Ver _plan_edificios().
    distribucion = forms.CharField(required=False, widget=forms.HiddenInput)
    estimado_personas_departamento = forms.IntegerField(
        label="Estimado de personas por departamento (opcional)",
        min_value=1, max_value=20, required=False,
        help_text="Es solo una referencia: te avisaremos cuando una unidad informe más personas, sin bloquearla.",
    )
    portada = forms.ImageField(label="Imagen de portada (opcional)", required=False, validators=[validar_imagen])

    # Sugerencias para el campo ciudad (el template las dibuja como <datalist>).
    ciudades_sugeridas = ciudades_chile()

    def clean(self):
        datos = super().clean()
        elegido = datos.get("formato_numeracion")
        datos["formato_numeracion"] = elegido or numeracion.COMPACTO
        if all(datos.get(c) for c in ("edificios", "numero_pisos", "viviendas_por_piso")):
            try:
                datos["plan_edificios"] = self._plan_edificios(datos)
            except forms.ValidationError as error:
                self.add_error(None, error)
                return datos
            mas_viviendas = max(p["viviendas_por_piso"] for p in datos["plan_edificios"])
            if mas_viviendas > numeracion.MAX_VIVIENDAS_COMPACTO:
                if not elegido:
                    # Formularios antiguos sin formato: se usa el de dos dígitos en vez de fallar.
                    datos["formato_numeracion"] = numeracion.DOS_DIGITOS
                elif elegido in numeracion.FORMATOS_CORTOS:
                    self.add_error("formato_numeracion", (
                        f"Con más de {numeracion.MAX_VIVIENDAS_COMPACTO} viviendas por piso no se puede usar "
                        "la numeración corta (el piso 1 vivienda 11 y el piso 11 vivienda 1 serían iguales). "
                        "Elige 1-302 o A-302."
                    ))
        return datos

    @staticmethod
    def _omitidas(valor, pisos, viviendas, nombre):
        """Valida {"piso": [posiciones]} y lo deja limpio: solo pisos y posiciones que existen."""
        if not valor:
            return {}
        if not isinstance(valor, dict):
            raise forms.ValidationError(f"La distribución de {nombre} no es válida.")
        limpio = {}
        for piso_txt, posiciones in valor.items():
            try:
                piso = int(piso_txt)
                posiciones = sorted({int(p) for p in posiciones})
            except (TypeError, ValueError):
                raise forms.ValidationError(f"La distribución de {nombre} no es válida.")
            posiciones = [p for p in posiciones if 1 <= p <= viviendas]
            if 1 <= piso <= pisos and posiciones:
                limpio[str(piso)] = posiciones
        return limpio

    def _plan_edificios(self, datos):
        return self.planificar(
            range(1, datos["edificios"] + 1), datos["numero_pisos"], datos["viviendas_por_piso"],
            datos.get("distribucion"), datos.get("formato_numeracion"),
        )

    @classmethod
    def planificar(cls, numeros, pisos, viviendas, distribucion, formato):
        """
        Configuración de cada edificio `numeros` (lo usan "Crear condominio" y el launch, y
        "Editar condominio" para los edificios que se agregan). Devuelve una lista de
        {numero, numero_pisos, viviendas_por_piso, posiciones_omitidas, subterraneo, estacionamientos}.
        """
        texto = (distribucion or "").strip()
        try:
            dist = json.loads(texto) if texto else {}
        except ValueError:
            raise forms.ValidationError("No se pudo leer la distribución de los edificios. Vuelve a intentarlo.")
        if not isinstance(dist, dict):
            dist = {}
        generales = cls._omitidas(dist.get("omitidas"), pisos, viviendas, "los pisos")
        por_edificio = dist.get("edificios") if isinstance(dist.get("edificios"), dict) else {}
        etiqueta = lambda n: numeracion.nombre_edificio(n, formato)

        plan = []
        for numero in numeros:
            conf = por_edificio.get(str(numero)) or {}
            if not isinstance(conf, dict):
                conf = {}
            if conf.get("distinto"):
                try:
                    p_ed, v_ed = int(conf.get("pisos")), int(conf.get("viviendas"))
                except (TypeError, ValueError):
                    raise forms.ValidationError(f"{etiqueta(numero)}: indica sus pisos y viviendas por piso.")
                if not 2 <= p_ed <= 20:
                    raise forms.ValidationError(f"{etiqueta(numero)}: los pisos deben estar entre 2 y 20.")
                if not 1 <= v_ed <= MAX_VIVIENDAS_POR_PISO:
                    raise forms.ValidationError(f"{etiqueta(numero)}: las viviendas por piso deben estar entre 1 y {MAX_VIVIENDAS_POR_PISO}.")
                omitidas = cls._omitidas(conf.get("omitidas"), p_ed, v_ed, etiqueta(numero))
            else:
                p_ed, v_ed, omitidas = pisos, viviendas, generales
            subterraneo = bool(conf.get("subterraneo"))
            try:
                estacionamientos = int(conf.get("estacionamientos") or 0) if subterraneo else 0
            except (TypeError, ValueError):
                raise forms.ValidationError(f"{etiqueta(numero)}: la cantidad de estacionamientos no es válida.")
            if not 0 <= estacionamientos <= MAX_ESTACIONAMIENTOS:
                raise forms.ValidationError(f"{etiqueta(numero)}: los estacionamientos deben estar entre 0 y {MAX_ESTACIONAMIENTOS}.")
            total = p_ed * v_ed - sum(len(v) for v in omitidas.values())
            if total < 1:
                raise forms.ValidationError(f"{etiqueta(numero)} quedó sin unidades: deja al menos una.")
            plan.append({
                "numero": numero, "numero_pisos": p_ed, "viviendas_por_piso": v_ed,
                "posiciones_omitidas": omitidas, "subterraneo": subterraneo,
                "estacionamientos": estacionamientos, "unidades": total,
            })
        return plan

    def clean_ciudad(self):
        # Si coincide con una ciudad de la lista, se usa su nombre exacto;
        # si no, se acepta lo escrito (comunas que la lista no incluye).
        escrito = " ".join(self.cleaned_data["ciudad"].split())
        por_nombre = {n.lower(): n for n in self.ciudades_sugeridas}
        return por_nombre.get(escrito.lower(), escrito.title())
